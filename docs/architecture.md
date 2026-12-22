# `ai-agent-ops-flow` Architecture Specification

| 항목 | 값 |
| :--- | :--- |
| **Package Release** | `v0.1.0` (`pyproject.toml`, `mcp_server/pyproject.toml`, `app/shared/runtime/version.py`) |
| **Architecture Generation** | `v4.1` (3단계 뺄셈 단순화 정렬 완료) |
| **Status** | `Implemented` |
| **Last Updated** | `2026-12-22` |
| **Design Records** | [v4_1_standard_stack.md](designs/v4_1_standard_stack.md) (v4.1 표준 스택 정렬 설계 기록) · [v4_architecture.md](designs/v4_architecture.md) (v3.0 → v4.0 델타 설계 정본, 무수정 보존) |
| **Companion Plan** | [implementation-plan.md](implementation-plan.md) (파일 경계, DDL, API/브로커/도구 계약, 검증 게이트 실측 결과) |

## 목차
1. [문제 정의 및 배경 (Problem Statement)](#1-문제-정의-및-배경-problem-statement)
2. [목표, 비목표 및 검증 시나리오 (Goals, Non-Goals & Verification Scenarios)](#2-목표-비목표-및-검증-시나리오-goals-non-goals--verification-scenarios)
3. [아키텍처 의사결정 및 4계층 5필드 ADR (Decisions & ADRs)](#3-아키텍처-의사결정-및-4계층-5필드-adr-decisions--adrs)
4. [제안 아키텍처 (Proposed Architecture)](#4-제안-아키텍처-proposed-architecture)
5. [리스크, 장애 모드, 보안 위협 모델 및 확장 임계선 (Risks, Failure Modes & Scaling Limits)](#5-리스크-장애-모드-보안-위협-모델-및-확장-임계선-risks-failure-modes--scaling-limits)
6. [정량 검증 실측 요약](#6-정량-검증-실측-요약)

---

## 1. 문제 정의 및 배경 (Problem Statement)

단일 프로세스 기반 AI 에이전트·RAG 프로토타입을 운영 환경에 그대로 배치하면 다섯 가지 구조적 운영 결함이 반복적으로 발생합니다.

1. **API 서버 수평 확장 불가 (로컬 ML 적재 및 인프로세스 상태 결합)**: `api` 프로세스 내부에 PyTorch/ONNX 추론 모델(3~4GiB), 인프로세스 Outbox 워커, 프로세스 로컬 스레드 락이 결합되면 `uvicorn --workers 1`에 묶여 수평 확장이 불가능하고, ML 초기화 실패 시 단순 채팅과 CRUD까지 동반 중단됩니다.
2. **원본 도메인과 검색 도메인의 결합 및 비동기 정합성 결함**: `ops` CRUD 테이블과 `knowledge` 검색 청크가 동일 스키마·단일 DB Role을 공유하면 경계가 무너집니다. 단순 비동기 분리만 수행하면 개정마다 물리 PK가 바뀌는 규정집에서 구버전 `UPSERT`가 `DELETE`를 덮어쓰는 역전 버그와, 대량 `UPSERT` 백로그 뒤에 `DELETE`가 막히는 Head-of-Line 블로킹이 발생합니다.
3. **LLM 벤더 강결합 및 SDK 경계 결함**: 앱이 특정 벤더 SDK를 직접 호출하면 Pre-Stream `429/503/504` 자동 폴백과 RPM/TPM 통제를 코드 수정 없이 수행할 수 없습니다. 게이트웨이 도입 시에도 `thought_signature` 기반 `tool_call['id']` 변동, 스트리밍 중 Langfuse 실제 폴백 모델명 누락, 이중 재시도, `reasoning_content` 사용자 노출, 조기 EOF 오인을 통제해야 합니다.
4. **운영 안전장치 및 정상 종료 예산 부재**: 스타트업 `options`와 prepared statement에 의존하면 PgBouncer Transaction Pooling과 충돌하며, 분산 스레드 락과 90s Graceful Shutdown 드레인이 없으면 롤링 배포와 동시 승인 경합 시 스트림 단절·중복 Webhook 실행이 발생합니다.
5. **표준 백엔드 스택 정합성 및 관측·운영 신뢰성 부재**: Raw SQL·커스텀 마이그레이션·커스텀 JSON 포매터만으로는 스키마 드리프트 검증(`alembic check`), 서드파티 로그 통합·민감 정보 마스킹, REST/SSE/TTFT 지연 분리 관측과 예측 가능한 종료 예산 보장이 어렵습니다.

`ai-agent-ops-flow` v4.1은 **사내 워크스페이스 Ops 허브** 도메인(`ops.board_posts`, `ops.policy_docs`, `ops.employees`, 외부 공휴일·Webhook MCP 도구)을 대상으로, **10컨테이너 이벤트 기반 도메인 분리 · 5노드 Bounded ReAct + HITL · SQLAlchemy 2.0 Async + Alembic · LiteLLM Proxy(`ops-chat`) · 자체 호스팅 `Infinity` INT8 ONNX · 비침투 Langfuse v5 어댑터**를 정합하게 결합한 레퍼런스 아키텍처입니다.

---

## 2. 목표, 비목표 및 검증 시나리오 (Goals, Non-Goals & Verification Scenarios)

### 2.1 Goals

- **4+2 표준 데이터 접근 & Alembic 무중단 스키마 관리**: `api`, `outbox-relay`, `rag-worker`, `mcp-server` 4개 서비스를 SQLAlchemy 2.0 Async(`postgresql+psycopg://`)로 표준화하고, `retrieval-service`와 LangGraph Checkpointer 풀 2곳만 `psycopg_pool` 기술적 예외로 고정합니다. `migrations/runner.py` 단일 진입점에서 레거시 v4.0 스탬프 → Alembic `upgrade("head")` → `AsyncPostgresSaver.setup()` → 3-Role `GRANT/REVOKE`(`ops.alembic_version` `42501`)를 원자 조율합니다.
- **LiteLLM Proxy 단일 AI 게이트웨이 (단일 `ops-chat` 체인)**: 모든 LLM(`ops-chat` + `ops-chat-fallback`) 및 ML(`ops-embed`, `ops-rerank`) 호출이 Config-Only + Redis 모드의 LiteLLM Proxy를 단일 경유합니다. `ops-chat`은 `gemini/gemini-3.5-flash-lite`(`reasoning_effort: low`, `drop_params: true`), 폴백은 `gemini/gemini-3.1-flash-lite`를 사용하며, `LiteLLMChatOpenAI`가 `x-litellm-model-name` 헤더를 `response_metadata["litellm_model_name"]`에 부착해 Langfuse v5에 불변 복사본(`response.model_copy(deep=True)`)으로 귀속합니다.
- **5노드 Bounded ReAct + 경계 안전 슬라이딩 윈도우 + 5서비스 Import 격리 계약**: `prepare_turn` → `agent_reasoner` ↔ `execute_read_tools` / `execute_write_tool(HITL)` → `finalize_turn` 5노드 단일 ReAct + Native Tool Calling으로 구성합니다. 세션 원문은 `AsyncPostgresSaver`와 `ops.chat_audit_logs`에 보존하되, 모델 호출 시 `trim_conversation_window(messages, max_turns=8)`로 `HumanMessage` 경계·도구 호출 쌍·진행 중 HITL 턴을 무손실 유지합니다. 5개 서비스(`api`, `outbox-relay`, `retrieval-service`, `rag-worker`, `mcp-server`) 런타임 import 격리는 서브프로세스 테스트로 강제하며, `RedisThreadLock`(EVALSHA Lua CAS, `LOCK_TTL_MS=120000`), PgBouncer 무분기 호환(`prepare_threshold=None`), 90s Graceful Shutdown(`73s < 90s`)을 적용합니다.
- **자체 호스팅 `Infinity` INT8 ONNX 및 Fail-Closed 장애 격리**: 사전 양자화 INT8 ONNX 캐시(`./.cache/infinity_onnx:ro`) 기반 `Infinity`(`BAAI/bge-m3`, `BAAI/bge-reranker-v2-m3`)를 별도 컨테이너로 분리해 로컬 10컨테이너 `< 6.5GiB`(`Infinity` 단독 `< 4.0GiB`, `rag-worker < 768m`, 워밍 기동 `< 60s`, `RERANK_TOP_K=12` p95 `< 2.0s`) 예산을 충족합니다. `retrieval-service`는 `asyncio.timeout(14.5)` + 전 모드 `SET LOCAL statement_timeout='3s'` + 리랭크 잔여 예산 `< 1.0s` Fail-Closed를 강제합니다.
- **전 서비스 100% JSON 구조화 로깅 · Prometheus 8종 지표 · 비침투 Langfuse v5 어댑터**: `structlog.stdlib.ProcessorFormatter` 어댑터와 `mcp-server` 동등 포매터로 5개 앱 서비스 부팅 첫 줄부터 민감 키·DSN 마스킹된 JSON을 출력합니다. `api`는 REST/SSE/TTFT 3종 Histogram 포함 8종 지표(`GET /metrics`)를 제공하고, `app/ops/api/infra/observability.py`(~166줄)는 `app/ops/api/chat/sse.py` 진입점 1곳에서만 `obs.trace_span(...)`으로 호출되는 비침투 Langfuse v5 어댑터로 동작합니다(비즈니스 코드 내 `observed_span` `0건`).

### 2.2 Non-Goals & 의도적 단순화

- **Intent Router & 2-Tier LLM 라우팅 (`intent_router`/`simple_answer`/`ops-fast`/`ops-main`)**: 단일 Native Tool Calling(`ops-chat`, `reasoning_effort: low`)으로 통합해 오분류·추가 라우터 홉 지연·이중 모델 설정 복잡도를 제거했습니다.
- **장기 프로필 메모리(`AsyncPostgresStore`, `/api/v1/memory`) & LLM 누적 요약(`summarize_and_prune`)**: 규정 수치 왜곡 위험 및 요약 LLM 지연/비용을 없애고 Checkpointer·감사 로그 원문은 보존한 채 `HumanMessage` 경계 8턴 슬라이딩 윈도우로 대체했습니다.
- **비즈니스 코드 내 수동 `observed_span` · 락 하트비트/펜싱 · `api-2` 복제 프로필**: `app/ops/api/chat/sse.py` 단일 진입점 `obs.trace_span()`으로 Langfuse 결합도를 0건으로 낮추고, 스트림 드레인(60s)보다 2배 긴 `120s` TTL Lua CAS + 즉시 해제로 동시성 직렬화를 단순화했습니다(상세는 [ADR-5](#adr-5-의도적-단순화--non-goals--trade-offs) 참조).
- **`api` 내부 `X-User-Id` Rate Limiter & 전 서비스 분산 OTel Collector / `traceparent`**: AI 비용 방어는 LiteLLM Proxy 별칭별 RPM/TPM 상한으로, HTTP 요청 제한은 운영 L7 Ingress/API Gateway 책임으로 일원화하며, 서비스 간 상관관계는 정규화된 W3C 32-hex `X-Trace-Id` 로그로 연결합니다.
- **미검증 클라우드 브로커 구현체(`aws_sns_sqs.py`), Prometheus/Grafana 서버 스택, 로컬 PgBouncer 컨테이너, LiteLLM DB 모드, S3/MinIO Claim-Check, 정식 OIDC/OAuth2·RBAC 서버, 전용 SPA 빌드 체인, Self-Hosted Langfuse 스택**: 비목표를 유지합니다(페이로드 UTF-8 `<= 200KiB` `413` 사전 차단 + 트랜잭션 내 최종 직렬화 검증, 정적 콘솔 무번들러 ES Modules `innerHTML` 0건).

### 2.3 서비스 도메인 및 대표 검증 시나리오

| 시나리오 | 대표 사용자 질의 / 상황 | 검증하는 아키텍처 역량 |
| :--- | :--- | :--- |
| **① 단일 ReAct 채팅 & Pre-Stream 폴백** | *"안녕하세요, 무엇을 도와줄 수 있나요?"* (`ops-chat` → `ops-chat-fallback`) | 단일 `ops-chat` Native Tool Calling, LiteLLM Proxy Pre-Stream 자동 폴백, `LiteLLMChatOpenAI` 관리 슬롯 + `response.model_copy(deep=True)` 기반 Langfuse 실제 모델명 귀속 |
| **② 동적 CRUD + 규정 개정·삭제 → 이벤트 기반 Hybrid RAG** | *"사내 규정 제4조 2항 경비 한도랑 방금 총무팀이 공지 게시판에 올린 12월 회식 예외 안내 알려줘."* | `ops` SQLAlchemy 2.0 `Depends` DI + 200KiB 사전 가드 → `outbox-relay` 배치 클레임/해제 → RabbitMQ 5-큐(`rag.index.delete` HoL 우회) → `rag-worker` 32행 분할 배치 UPSERT → `retrieval-service` `asyncio.timeout(14.5)` 3채널 RRF + Rerank |
| **③ MCP 도구 + HITL + 분산 락 & 90s Graceful Drain** | *"내 잔여 연차랑 다음 주 수~금 공휴일 제외 차감 일수 계산하고 총무팀에 사전 안내 알림 보내줘."* | `RedisThreadLock` EVALSHA Lua CAS(`120s` TTL) `409` 직렬화·`release_lock_bounded`, `mcp-server`(SQLAlchemy Core VIEW 3종 + 공유 `httpx.AsyncClient` + `/ready 200/503`), `SIGTERM` `73s < 90s` 드레인(Langfuse 3s 데몬 스레드) |
| **④ 경계 안전 슬라이딩 윈도우 & `Infinity` Fail-Closed** | 다턴 대화(8턴 초과 누적) 및 `Infinity` 중지 상황 | `AsyncPostgresSaver`·`ops.chat_audit_logs` 원문 보존 + `trim_conversation_window(max_turns=8)`(`HumanMessage` 경계·도구 쌍 무손실), `Infinity` 중단 시 `RAG_SERVICE_UNAVAILABLE` Fail-Closed 및 `/ready 200` 유지 |

---

## 3. 아키텍처 의사결정 및 4계층 5필드 ADR (Decisions & ADRs)

### 3.1 v4.0 핵심 플랫폼 결정 요약 (계승)

| 설계 영역 | 채택안 | 트레이드오프 근거 |
| :--- | :--- | :--- |
| **AI 게이트웨이 & LLM 체인** | LiteLLM Proxy(Config-Only + Redis `db 1`) + `LiteLLMChatOpenAI`, 단일 `ops-chat` 체인(`gemini/gemini-3.5-flash-lite`, 폴백 `gemini/gemini-3.1-flash-lite`, `drop_params: true`) | Config-Only 모드로 이중 DB·이중 Langfuse Span을 제거하면서 Pre-Stream 폴백과 RPM/TPM 통제를 일원화합니다. |
| **임베딩·리랭킹 서빙** | 사전 양자화 INT8 ONNX 호스트 캐시(`./.cache/infinity_onnx:ro`) + 자체 호스팅 `Infinity` (`BAAI/bge-m3`, `BAAI/bge-reranker-v2-m3`) | `api`에서 로컬 ML을 제거해 수평 확장을 해제하고 벡터 공간·`0.35` Sigmoid 컷오프 일관성을 유지합니다. |
| **스키마/Role 격리** | PG 17 단일 인스턴스 내 `ops`/`knowledge`/`extensions` 스키마 + `ops_api_rw`/`knowledge_rw`/`mcp_readonly` 3 Role + `public` 회수 | 교차 스키마 접근을 `SQLSTATE 42501`로 차단하고 `KNOWLEDGE_DB_DSN` 물리 분리만으로 DB 스케일아웃이 가능합니다. |
| **이벤트 동기화 & 삭제 격리** | `ops.domain_outbox` → `outbox-relay` → RabbitMQ 5-큐(`rag.index.delete` 독립 채널) → `rag-worker` 단조 `(source_version, op_rank)` Atomic Swap | 대량 `UPSERT` 백로그·`Infinity` 장애와 무관하게 `<= 5s` 내 삭제를 반영하고 `EventPublisher`/`EventConsumer` `Protocol`로 AWS SNS+SQS 교체 경계를 유지합니다. |
| **분산 락 & 대화 컨텍스트** | `RedisThreadLock`(EVALSHA Lua CAS, `LOCK_TTL_MS=120000`) + `AsyncPostgresSaver` + `trim_conversation_window(max_turns=8)` + 동기 `ops.chat_audit_logs` | 스레드별 동시 스트림 직렬화, Redis 장애 시 `/ready 200` 보존, 원문 손실 없는 컨텍스트 길이 제어를 달성합니다. |

### 3.2 v4.1 아키텍처 의사결정 기록 (4계층 5필드 ADR)

#### ADR-1: 데이터 접근 계층 & 스키마 마이그레이션 (`SQLAlchemy 2.0 Async` + `Alembic`)

- **Decision**: 업무·워커·뷰 조회 4개 서비스(`api`, `outbox-relay`, `rag-worker`, `mcp-server`)를 단일 드라이버 `postgresql+psycopg://` 기반 **SQLAlchemy 2.0 Async**(`app/shared/db/sqlalchemy.py`, `app/ops/common/models.py`, `app/ops/api/{posts,policies,employees,chat}/models.py`, `app/knowledge/worker/models.py`, `mcp_server/core/{database,views}.py`)로 표준화하고, 스키마 변경 관리를 **Alembic**(`migrations/env.py`, 동기 `NullPool`, `target_metadata = OpsBase.metadata`)으로 전환한다. 스키마 적용·`AsyncPostgresSaver.setup()`·3-Role 권한 설정은 `python -m migrations.runner` 단일 진입점으로 고정한다.
- **Context & Evidence**: v4.0의 Raw `psycopg 3` 문자열 SQL과 수동 `001_init.sql`은 스키마 변경 시 모델·SQL 간 정적 타입 검증과 자동 드리프트 탐지(`alembic check`)를 제공하지 못했다. `api`의 3-Tier 세션 수명주기(일반 CRUD `get_ops_session`, 외부 I/O 분리 `get_ops_session_factory`, 장수명 SSE `get_optional_ops_session_factory`), `rag-worker` 32행 분할 배치 UPSERT(`query_cache_size=200`, 잔여 배치 `compiled_cache=None`), `migrations/env.py`의 `connect` 훅 `commit()` + `begin` 훅 `SET LOCAL lock_timeout='5s'` + 2중 `include_name`/`include_object` 필터로 PgBouncer 호환(`prepare_threshold=None`, `pg_prepared_statements == 0`)과 기존 v4.0 볼륨 무중단 전환(`stamp` → `upgrade`)을 확보했다.
- **Rejected Alternatives**:
  - *Alternative A (Raw `psycopg 3` + 커스텀 SQL 러너 유지)*: 정적 모델, 표준 리비전 그래프, `alembic check` 자동 드리프트 검증 부재.
  - *Alternative B (`ops` 도메인 2서비스만 SQLAlchemy 전환)*: `rag-worker`와 `mcp-server`가 Raw SQL로 남아 데이터 접근 규약이 이원화됨.
  - *Alternative D (`asyncpg` 드라이버 혼용)*: LangGraph·`retrieval-service`·`migrations`가 `psycopg 3`를 사용하므로 드라이버 2종 분열 및 PgBouncer 설정·예외 매핑 이중화 발생.
  - *Alternative E (`migrations/env.py` 내 `asyncio.run()` 비동기 엔진)*: `pytest-asyncio` 실행 중 루프에서 `await apply_migrations()` 호출 시 `RuntimeError` 충돌.
- **Consequences & Limits**: `sqlalchemy`/`greenlet`/`alembic` 추가로 4개 서비스 총 RSS가 약 `+80~140MiB` 증가하나 10컨테이너 `< 6.5GiB` 예산 내 여유가 충분하다. `KnowledgeBase` 2테이블과 `mcp_server/core/views.py` VIEW 3종은 `alembic check` 제외 대상이므로 `tests/integration/test_alembic_and_orm.py`의 `information_schema` 일치 테스트로 드리프트를 보완한다. `0001_v4_0_baseline.py`의 `downgrade()`는 데이터 보호를 위해 차단된다.
- **Exit / Revisit Trigger**: `knowledge` 스키마 테이블이 5개 이상으로 확장되어 독립 리비전 이력이 필요해지거나 `KNOWLEDGE_DB_DSN` 물리 분리 시 `knowledge` 전용 Alembic 멀티-DB 섹션을 신설한다. `api` 다중 레플리카 확장 시 PgBouncer Transaction Pooling을 앞단에 배치한다(코드 무분기).

#### ADR-2: 구조화 로깅 · Prometheus 8종 지표 · 비침투 Langfuse v5 어댑터 (`structlog` + `prometheus-client` + Langfuse v5)

- **Decision**: `app/shared/runtime/logging.py`에 **`structlog.stdlib.ProcessorFormatter` 어댑터**를 채택하고, 앱 전 5개 서비스의 기존 stdlib `logging.getLogger(__name__)` 및 `extra={"event": ...}` 콜사이트는 무변경 유지한다. `api`, `retrieval-service`, `mcp-server` 3개 HTTP 서비스는 `uvicorn` 부팅 시 `log_config=None`(및 `fastmcp`/`mcp` 핸들러 정리)을 적용해 부팅 첫 줄부터 100% JSON 로그를 출력하며, 민감 키(`authorization`, `password`, `secret`, `*_token`, `*_api_key`, `*_master_key`; `lock_token`/`*_tokens`/`token_count` 제외)와 DSN 자격증명을 `"[REDACTED]"`로 마스킹한다. `api` `GET /metrics`에 REST·SSE·TTFT 3종 Histogram을 포함한 8종 지표를 제공하고, Langfuse 관측은 `app/ops/api/infra/observability.py`(~166줄) 비침투 어댑터를 통해 **`app/ops/api/chat/sse.py` 진입점 1곳에서만 `obs.trace_span(...)`으로 호출**하며, 서비스 간 상관관계는 W3C 32-hex `X-Trace-Id` 로그로 연결한다.
- **Context & Evidence**: `structlog.stdlib.ProcessorFormatter`는 `foreign_pre_chain`으로 stdlib·서드파티(`uvicorn*`, `sqlalchemy`, `alembic`, `httpx`, `psycopg`, `aio_pika`) 로그를 단일 파이프라인으로 통합하면서 `event`/`message` 계약을 보존하고, `APP_ENV=production`에서는 JSON 포맷을 강제한다. `app/ops/api/infra/observability.py`는 `_active_observability_var`/`observed_span`/`ObservationScope` 등 비즈니스 침투 API를 제거해 `trace_span()`과 `LiteLLMAwareCallbackHandler`(`response.model_copy(deep=True)` 기반 실제 모델명 귀속)만 캡슐화했다.
- **Rejected Alternatives**:
  - *Alternative F (커스텀 stdlib `JsonLogFormatter` 단독 유지)*: 서드파티 로그 통합, 재귀 민감 정보 마스킹, 환경별 `json`/`console` 렌더러 전환을 직접 유지보수해야 함.
  - *비즈니스 노드·클라이언트 전반에 수동 `observed_span()` 분산 배치*: LangGraph 노드의 상태/에러 분기와 Langfuse 컨텍스트 매니저 결합으로 테스트·비즈니스 로직 가독성 저하.
  - *전 서비스 OTel Collector / `traceparent` 분산 트레이싱 도입*: 로컬 `< 6.5GiB` RAM 예산 초과 및 수집 백엔드 운영 복잡도 증가.
- **Consequences & Limits**: `mcp-server`는 `app/shared/` 비의존 경계를 유지하기 위해 `mcp_server/core/logging.py`에 동등한 `McpJsonFormatter`를 자체 보유하며, `tests/unit/test_logging_and_metrics.py`로 `app/shared/runtime/logging.py`와의 스키마·마스킹 동등성을 검증한다. 서비스 간 지연 워터폴은 `X-Trace-Id` 로그 집계를 통해 추적한다.
- **Exit / Revisit Trigger**: 멀티 서비스 간 자동 p99 워터폴 분산 추적이 필요해지는 운영 단계에서 `X-Trace-Id` 로그 상관관계를 W3C `traceparent` + OTel Collector로 승격한다.

#### ADR-3: 공식 기술적 예외 2경계 (`retrieval-service` & LangGraph Checkpointer `psycopg_pool`)

- **Decision**: **`retrieval-service`**(`app/knowledge/api/search/repository.py`, `app/knowledge/api/sync/repository.py`)와 **`api`의 LangGraph 체크포인터 풀**(`AsyncPostgresSaver`) 2개 경계는 SQLAlchemy로 전환하지 않고 `app/shared/db/pool.py`의 순수 `psycopg_pool.AsyncConnectionPool`(`prepare_threshold=None`, `timeout=5s`, `max_lifetime=1800`, `max_idle=300`, `check=check_connection`)을 공식 기술적 예외로 유지한다.
- **Context & Evidence**: `retrieval-service` 검색 핫패스는 `SET LOCAL hnsw.iterative_scan = 'relaxed_order'`, `SET LOCAL statement_timeout = '3s'`, `pgvector` `<=>`, `ts_rank_cd`, `pg_bigm` `LIKE ANY(unnest)`, 3-way `FULL OUTER JOIN` RRF CTE로 구성된 순수 PostgreSQL 네이티브 쿼리이며, `Kiwi(model_type="cong")` 적재만으로 `593.9MiB / 768m`을 점유한다. 같은 프로세스의 `sync/repository.py`까지 `psycopg_pool`로 통일해야 `sqlalchemy`·`alembic` 미로드를 강제해 추가 RSS(`+0MiB`)를 방지할 수 있다. LangGraph `AsyncPostgresSaver`는 SDK 생성자 계약상 `psycopg_pool.AsyncConnectionPool(autocommit=True, row_factory=dict_row)`을 직접 요구한다.
- **Rejected Alternatives**:
  - *Alternative C (`retrieval-service` 및 LangGraph 풀까지 전면 SQLAlchemy 전환)*: LangGraph SDK 계약 불일치 및 `retrieval-service` `768m` 메모리 상한 압박, 순수 PG 네이티브 RRF SQL의 불필요한 추상화.
- **Consequences & Limits**: `app/shared/db/pool.py`는 최상단 `sqlalchemy` import 금지 계약을 지키며, `tests/unit/test_import_isolation.py` 서브프로세스 프로브가 `retrieval-service`의 `sqlalchemy`/`alembic` 미로드를 CI 단계에서 강제한다. `retrieval-service`는 `asyncio.timeout(14.5)` + `aembed_query` ∥ Kiwi 병렬화 + 전 모드 `SET LOCAL statement_timeout='3s'` + 리랭크 직전 `< 1.0s` 예산 차단으로 `RetrievalClient(16s)` 상한 내 응답을 보장한다.
- **Exit / Revisit Trigger**: LangGraph가 SQLAlchemy Async 네이티브 체크포인터를 공식 지원하거나, `retrieval-service`를 전용 검색 엔진/사이드카로 분리해 메모리 여유가 확보될 때 재검토한다.

#### ADR-4: 기각된 외부 라이브러리 대안 5종 (Alternative G–K) 및 단일 `Dockerfile` 정책 (Alternative L)

- **Decision**: 아래 5종의 외부 라이브러리는 운영 불변식과의 충돌을 근거로 채택하지 않고 현행 검증된 경량 구현을 유지하며, 로컬 `app/` 4개 서비스는 단일 `Dockerfile` + 프로세스 런타임 import 격리를 유지한다.
  1. **`sse-starlette` 기각 (Alternative G)** → `app/ops/api/chat/sse.py` 장기 waiter 재사용 + 15초 `: keepalive\n\n` 유지
  2. **`prometheus-fastapi-instrumentator` 기각 (Alternative H)** → `app/shared/http/middleware.py` `TraceIdMiddleware` `on_request_complete` + 격리 `CollectorRegistry` REST/SSE/TTFT 3종 Histogram 유지
  3. **`redis-py Lock` / `aioredlock` 기각 (Alternative I)** → `app/ops/api/infra/locks.py` `RedisThreadLock` (`register_script()` EVALSHA Lua CAS) 유지
  4. **`FastStream` / `Celery` 기각 (Alternative J)** → `app/shared/broker/rabbitmq.py` `EventPublisher`/`EventConsumer` `Protocol` + `aio-pika` 어댑터(`0.5s` nack 백오프) 유지
  5. **`tenacity` 기각 (Alternative K)** → LLM `max_retries=0` / ML `num_retries=0` / Webhook `FAILED_NO_RETRY` / DB 영속 `next_retry_at` + `stop_event.wait` 유지
  6. **단일 `Dockerfile` 유지 (Alternative L)** → 로컬 Compose 빌드 캐시 효율 + `mcp-server` 독립 이미지 유지, 4서비스 서브프로세스 격리 테스트로 누출 차단
- **Context & Evidence**: `sse-starlette`는 PID 1 `DrainingUvicornServer`와 `LockReleasingStreamingResponse` 단일 락 해제 소유자·function-scope `pytest` 루프와 충돌한다. `prometheus-fastapi-instrumentator`는 전역 `REGISTRY` 오염과 REST/SSE 지표 혼입을 유발한다. `redis-py Lock`/`aioredlock`은 `ThreadLock` Protocol DI 및 비블로킹 단발 `SET NX PX` + owner 검증 `DEL` 계약과 맞지 않는다. `FastStream`/`Celery`는 `api`의 `aio_pika` 격리, Confirm-before-ACK, `upsert`/`delete` 2커넥션 HoL 격리를 훼손하며, `tenacity`는 의도적 0회 재시도 경계를 무너뜨린다.
- **Consequences & Limits**: 소규모 인프라 어댑터(`sse.py`, `locks.py`, `rabbitmq.py`, `metrics.py`)를 직접 유지보수해야 하며, CI 서브프로세스 격리 프로브가 `app/` 서비스 간 패키지 누출을 차단한다.
- **Exit / Revisit Trigger**: 운영 Kubernetes 배포 전환 시 `pyproject.toml` extras 기반 멀티타깃 `Dockerfile`로 분리해 이미지 크기와 공격 표면을 축소한다.

#### ADR-5: 의도적 단순화 · Non-Goals & Trade-offs (3단계 뺄셈 리팩토링)

- **Decision**: 핵심 아키텍처 경계(`retrieval-service` 분리, 3-Role DB 최소권한, Outbox + RabbitMQ HoL 우회, Bounded ReAct + HITL)를 선명히 유지하면서 과도한 인지·유지보수 부채를 일으킨 3개 축을 의도적으로 제거한다.
  1. **Intent Router & 2-Tier 모델 제거 → 단일 `ops-chat` + Native Tool Calling**: `intent_router`, `simple_answer`, `RouteDecision`, `ops-fast`/`ops-main` 분리를 제거하고 `ModelRouter.get_chat_model()` + `ops-chat` (`gemini/gemini-3.5-flash-lite`, `reasoning_effort: low`, `drop_params: true`) + `ops-chat-fallback`으로 단일화한다.
  2. **장기 프로필 메모리 & LLM 누적 요약 제거 → `HumanMessage` 경계 슬라이딩 윈도우**: `app/ops/agent/memory.py`, `app/ops/api/v1/memory.py`, `AsyncPostgresStore`, `summarize_and_prune`과 프론트엔드 `memory-drawer.js`를 제거하고, `trim_conversation_window(messages, max_turns=8)`로 추론/폴백 시점에만 최근 8턴을 결정적으로 슬라이싱한다.
  3. **비침투 관측성 어댑터 & 여유 TTL Lua CAS 락 (`api-2`·하트비트 제거)**: 비즈니스 코드 내 수동 `observed_span` 7곳을 제거해 `app/ops/api/chat/sse.py` 진입점 1곳의 `obs.trace_span()`으로 축소하고, `RedisThreadLock`의 하트비트·자가 펜싱·`bg_tasks` 드레인·`api-2` 복제 프로필을 제거해 `LOCK_TTL_MS=120000` Lua CAS + `73s < 90s` 드레인으로 단순화한다.
- **Context & Evidence**:
  - 동일 Gemini Flash Lite 체인에서 `intent_router` 추가는 불필요한 LLM 왕복 1회(실측 평균 지연 증가)와 오분류 리스크만 낳았다.
  - 백그라운드 프로필 추출과 LLM 요약은 사내 경비/휴가 규정 수치 왜곡 가능성과 요약 LLM 지연·토큰 비용, `bg_tasks` 드레인 복잡도를 동반했다. 반면 `AsyncPostgresSaver`와 `ops.chat_audit_logs`에 원문은 그대로 남기면서 `HumanMessage` 경계 슬라이딩 윈도우를 적용하면 도구 호출 쌍(`AIMessage(tool_calls)` + `ToolMessage`)과 진행 중 HITL 턴을 무손실로 지키면서 컨텍스트 길이를 예측 가능하게 제어할 수 있다.
  - `observed_span`이 노드·클라이언트에 흩어져 있으면 비즈니스 코드가 Langfuse SDK 상태에 직접 결합된다. SSE 스트림 최대 수명(55s 드레인 + 5s 버퍼 = 60s)의 2배인 `120s` TTL Lua CAS는 정상 완료·연결 끊김·드레인 종료 시 `LockReleasingStreamingResponse`가 즉시 `DEL` 해제하므로 하트비트 태스크 없이도 안전하다.
- **Rejected Alternatives**: 2-Tier 라우팅·장기 프로필 추출·분산 락 하트비트/펜싱·`api-2` 2레플리카 Compose 프로필·프론트엔드 Prometheus 파서(`metrics.js`) 및 노드 디버그 패널(`renderExecutionDetails`) 유지.
- **Consequences & Limits**: 사용자별 장기 선호 프로필 저장과 크로스 스레드 개인화는 제공하지 않으며, 단일 턴이 120초를 초과하는 장시간 작업으로 확장될 경우 락 TTL 상향 또는 갱신 도입을 재검토해야 한다. 대신 코드베이스·테스트·스크립트 복잡도를 대폭 줄여 `retrieval-service` 분리와 3-Role DB 격리라는 본질적 아키텍처 가치가 명확해졌다.
- **Exit / Revisit Trigger**: 프로덕션 멀티 모델(경량 모델 vs 고비용 추론 모델) 분리가 비용상 필수이거나, 120초를 초과하는 장수명 비동기 에이전트 워크플로가 도입될 때 해당 축만 선택적으로 재도입한다.

---

## 4. 제안 아키텍처 (Proposed Architecture)

### 4.1 10컨테이너 시스템 토폴로지 및 패키지 경계

```mermaid
flowchart LR
    Client["Client / Web Console / Swagger"]

    subgraph OpsDomain["Ops Domain (Role: ops_api_rw, Schema: ops)"]
        API["api:8000 (FastAPI + 5-Node LangGraph + BFF + /metrics\nSQLAlchemy 4+2 + LangGraph Pool 8)"]
        Relay["outbox-relay (SQLAlchemy 1+1\n2-Phase Claim + Confirm)"]
    end

    subgraph ToolDomain["MCP Tool Domain (Role: mcp_readonly, 독립 이미지)"]
        MCP["mcp-server:8001 (FastMCP stateless_http\nSQLAlchemy Core VIEW 2+2 + /ready)"]
    end

    subgraph KnowledgeDomain["Knowledge Domain (Role: knowledge_rw, Schema: knowledge + extensions)"]
        Worker["rag-worker (SQLAlchemy 2+2\nKiwi + 32-Row Batch Atomic Swap)"]
        Retrieval["retrieval-service:8002 (psycopg_pool 6 예외\n14.5s Timeout + 3-Ch RRF + Rerank)"]
    end

    subgraph AIGateway["AI Gateway & Local ML"]
        LiteLLM["litellm:4000 (Config-Only + Redis DB1)"]
        Infinity["infinity:7997 (INT8 ONNX :ro mount)"]
    end

    subgraph Infra["Core Infrastructure"]
        PG["postgres:5432 (PG17 ops / knowledge / extensions)"]
        Redis["redis:6379 (64MiB noeviction, DB0 Lock / DB1 GW)"]
        RMQ["rabbitmq:5672 (5 Queues: Quorum + Fixed Retry + DLQ)"]
    end

    ExtLLM["External LLM (Gemini 3.5 / 3.1 Flash Lite)"]
    ExtHoliday["Nager.Date Holiday API"]
    ExtWebhook["Team Webhook (Allowlist)"]
    Langfuse["Langfuse v5 OTel (Cloud / Self-Hosted)"]

    Client -->|"HTTP / SSE + X-User-Id + X-Trace-Id"| API
    API -->|"ops ORM / Checkpointer / Outbox / Audit"| PG
    API -->|"EVALSHA Lua CAS Lock (TTL 120s)"| Redis
    API -->|"LiteLLMChatOpenAI ops-chat"| LiteLLM
    API -->|"POST /v1/search + GET /v1/sync-status (Bearer)"| Retrieval
    API -->|"Streamable HTTP /mcp (Bearer)"| MCP
    API -.->|"sse.py obs.trace_span + CallbackHandler"| Langfuse

    Relay -->|"Short Tx Claim ops.domain_outbox"| PG
    Relay -->|"Publisher Confirm (upsert / delete)"| RMQ

    RMQ -->|"rag.index.upsert + rag.index.delete"| Worker
    Worker -->|"POST /v1/embeddings (batch 16)"| LiteLLM
    Worker -->|"32-Row Chunked Batch Atomic Swap"| PG

    Retrieval -->|"POST /v1/embeddings + /v1/rerank"| LiteLLM
    Retrieval -->|"3-Channel Hybrid SQL (statement_timeout=3s)"| PG

    LiteLLM -->|"Cooldowns / Rate Limit (DB1)"| Redis
    LiteLLM -->|"Pre-Stream Fallback"| ExtLLM
    LiteLLM -->|"Embeddings + Rerank (num_retries=0)"| Infinity

    MCP -->|"SELECT active VIEWs only (Core Table)"| PG
    MCP -->|"Shared AsyncClient (follow_redirects=False)"| ExtHoliday
    MCP -->|"X-Idempotency-Key"| ExtWebhook
```

#### 패키지 경계 및 5서비스 Import 격리 불변식

- **`app/shared/` (다중 도메인 `ops` + `knowledge` 공용 전용, 모든 `__init__.py` 0바이트 빈 파일 유지 — 교차 로드 원천 차단)**:
  - `contracts/`: 순수 서비스 간 계약(`stdlib` + `pydantic` 전용; MSA 분리 시 최우선 공유 패키지) — `content.py`(정규화·해시·게시글 포맷), `enums.py`(7종 `StrEnum`), `events.py`(`KnowledgeSyncEvent` & 200KiB 검증기), `retrieval.py`(`retrieval-service` ↔ `api` 정본 DTO 6종).
  - `runtime/`: 전 서비스 공용 경량 런타임 기반(`fastapi`/`sqlalchemy`/`pgvector` 비의존) — `config.py`(`BaseServiceSettings`, KST, Fail-Closed DSN/URL/시크릿 검증), `heartbeat.py`, `logging.py`(`structlog.stdlib.ProcessorFormatter` JSON/Console 로거, 민감 키·DSN 마스킹, `X-Trace-Id`), `version.py`(`APP_VERSION = "0.1.0"`, `APP_VERSION_SHORT = "v0.1"`).
  - `http/`: HTTP/ASGI 서비스 전용(`api`, `retrieval-service` 전용; `outbox-relay`·`rag-worker` 비임포트) — `errors.py`(`ApiError`, 422 포매터, 전역 500 JSON 안전망), `middleware.py`(순수 ASGI `TraceIdMiddleware` & `SecurityHeadersMiddleware`).
  - `db/`: DB 접근 기반(`db/__init__.py` 빈 파일 엄수) — `pool.py`(순수 `psycopg_pool` 예외 팩토리, `sqlalchemy` 금지, `pgvector` 지연 임포트), `sqlalchemy.py`(SQLAlchemy 2.0 Async 엔진·세션·헬스체크, `retrieval-service` 미사용).
  - `broker/`: `protocol.py`(`EventPublisher`/`EventConsumer` `Protocol`, 5-큐 상수) + `rabbitmq.py`(지연 import `aio-pika` 어댑터).
- **`app/ops/` (Bounded Context: `ops` 스키마 — `common/`, `api/`, `worker/` 3분할, `api` ↔ `worker` 상호 import 금지)**:
  - `common/`: `ops` 도메인 공용(`fastapi`/`langgraph`/`aio_pika` 비의존) — `config.py`(`BaseOpsSettings`, `OpsSettings`, `RelaySettings`), `models.py`(`OpsBase` & `DomainOutbox`).
  - `api/` (`api` 전용 — Vertical Slice + `core/` + `infra/`, 슬라이스 간 교차 import 0건, 일관 3계층 `router → service → repository` SRP 경계 AST 강제):
    - 루트 진입점: `server.py`(PID 1 드레인 서버, Dockerfile `CMD ["python", "-m", "app.ops.api.server"]`), `main.py`(순수 Composition Root + `STATIC_DIR = parents[2] / "static"` 마운트 + `/`).
    - `core/`: `auth.py`, `dependencies.py`(`OpsRuntimeDep`, 3-Tier DB 세션 DI, `require_not_draining`), `errors.py`(`RepositoryNotFoundError`, `OptimisticLockConflictError`, `DB_POOL_TIMEOUT_ERRORS`, 전역 핸들러), `metrics.py`(8종 지표), `outbox.py`(`DomainOutbox` 트랜잭션 적재 헬퍼), `runtime.py`(영속 `OpsRuntime`, `73s < 90s` 종료).
    - `infra/`: 외부/AI 인프라 어댑터 — `llm.py`(`LiteLLMChatOpenAI`, `ModelRouter.get_chat_model()`), `locks.py`(`RedisThreadLock` EVALSHA Lua CAS `120s` TTL, `release_lock_bounded`), `mcp_client.py`, `observability.py`(~166줄 비침투 Langfuse v5 어댑터), `retrieval_client.py`(순수 HTTP 클라이언트).
    - 도메인/기능 슬라이스: `system/{router,schemas}.py`(`/health`, `/ready`, `/metrics`), `posts/{models,schemas,repository,service,router}.py`, `policies/{models,schemas,repository,service,router}.py`, `employees/models.py`(`Employee(OpsBase)`), `rag/{router,schemas,repository,service}.py`(BFF `/api/v1/rag/sync-status` Outbox 집계 + fail-open 조합), `chat/{models,schemas,repository,dependencies,guards,service,sse_protocol,sse,router}.py` + 내재 AI 엔진 `chat/agent/{state,prompts,tools,graph}.py` & `chat/agent/nodes/{streaming,tool_execution,reasoning}.py`.
  - `worker/` (`outbox-relay` 전용 — `python -m app.ops.worker.main`, `app.ops.api` 비의존): `main.py`(진입점), `service.py`(`OutboxRelay` — 폴링·백오프·하트비트·브로커 발행 오케스트레이터), `repository.py`(2-Phase Claim/Lease 회수/Confirm/Retry·DLQ 순수 SQLAlchemy 쿼리).
- **`app/knowledge/` (Bounded Context: `knowledge` 스키마 — `common/`, `api/`, `worker/` 3분할, `api` ↔ `worker` 상호 import 금지)**:
  - `common/`: `config.py`(`BaseKnowledgeSettings`, `KnowledgeWorkerSettings`, `RetrievalSettings`), `ml_client.py`(`EmbeddingsProtocol`/`RerankerProtocol`), `tokenizer.py`(Kiwi `cong` 공용, `sqlalchemy` 비의존).
  - `api/` (`retrieval-service` 전용 — `ops/api/`와 1:1 대칭 Vertical Slice 3계층, 순수 `psycopg_pool` 예외, `python -m app.knowledge.api.main` `log_config=None`):
    - 루트 진입점: `main.py`(순수 Composition Root + Uvicorn 진입점).
    - `core/`: `auth.py`(`require_internal_token`), `dependencies.py`(`RetrievalRuntimeDep`, `KnowledgePoolDep`), `errors.py`(`register_error_handlers`), `runtime.py`(`RetrievalRuntime`).
    - 도메인/기능 슬라이스(교차 import 0건, SRP AST 강제): `system/{router,schemas}.py`(`/health`, `/ready`), `search/{router,service,repository}.py`(3채널 RRF SQL과 검색 알고리즘·정책·오케스트레이션 분리), `sync/{router,service,repository}.py`(동기화 상태 SQL과 집계·오류 코드 정규화 분리).
  - `worker/` (`rag-worker` 전용 — `ops/worker/`와 파일명 1:1 대칭, `python -m app.knowledge.worker.main`, `app.knowledge.api` 비의존): `main.py`(진입점), `service.py`(`KnowledgeIndexer` — 파이프라인 오케스트레이션·트랜잭션 경계·예외 분류), `repository.py`(순수 32행 분할 배치 UPSERT/LWW/advisory lock SQL), `models.py`(`KnowledgeBase` 2테이블 + `Vector(1024)` + `Computed` `tsv_content`), `chunker.py`.
- **`app/static/`**: 번들러 없는 정적 HTML + 분할 CSS(`css/{tokens,layout,chat,crud,sync}.css`) + ES Module JS(`js/{main,config,state,api,dom,markdown,sse}.js`, `js/views/{chat,posts,policies,sync}.js`, `js/components/{confirm-dialog,detail-dialog}.js`), `innerHTML` 0건 원칙, 채팅(1줄 진행 표시·Markdown·접이식 출처·HITL)·게시글·규정·동기화 4개 핵심 뷰.
- **`mcp_server/` (완전 독립 이미지)**: `mcp_server/Dockerfile`, `mcp_server/pyproject.toml`, `mcp_server/uv.lock`, `server.py`(진입점 `create_mcp_server`/`main` + `/health`·`/ready` 시스템 라우트 등록, `show_banner=False`, `uvicorn_config={"log_config": None}`), `core/{config,database,logging,runtime,views}.py`(`McpServerSettings`, `McpJsonFormatter`, `McpRuntime`, Core `Table` VIEW 3종), `tools/{external,rdb,registry}.py`(VIEW 조회·공휴일·allowlist Webhook·순수 FastMCP 도구 등록).
- **단일 `Dockerfile` 런타임 Import 격리 vs 운영 K8s 멀티타깃 경로**: 로컬 Compose에서는 빌드 캐시 효율을 위해 4개 `app/` 서비스가 단일 `Dockerfile`(`python:3.12.10-slim-bookworm`, 비루트 `appuser` UID `10001`)을 공유하되, `tests/unit/test_import_isolation.py`의 5개 서비스 서브프로세스 격리 프로브로 런타임 경계를 강제한다. 운영 K8s 전환 시 `pyproject.toml` extras 기반 멀티타깃 `Dockerfile`로 분리한다.

---

### 4.2 PostgreSQL 17 스키마·Role 격리 및 4+2 DB 매트릭스 (PgBouncer 무분기)

| 서비스 | DB Role | v4.1 구현체 | `search_path` / 타임아웃 | 풀 구성 (`prepare_threshold=None`, `options` 없음) | 1x 커넥션 상한 |
| :--- | :--- | :--- | :---: | :--- | :---: |
| **`api` (Ops)** | `ops_api_rw` | SQLAlchemy 2.0 Async (`app/shared/db/sqlalchemy.py`) | `ops` (`15s`/`30s`) | `pool_size=4, max_overflow=2` (max 6) | `6` |
| **`api` (LangGraph)** | `ops_api_rw` | `psycopg_pool` **(예외)** | `ops` (`15s`/`30s`) | `max_size=8` (`autocommit=True, dict_row`) | `8` |
| **`outbox-relay`** | `ops_api_rw` | SQLAlchemy 2.0 Async (`app/shared/db/sqlalchemy.py`) | `ops` (`15s`/`30s`) | `pool_size=1, max_overflow=1` (max 2) | `2` |
| **`rag-worker`** | `knowledge_rw` | SQLAlchemy 2.0 Async (`app/shared/db/sqlalchemy.py`) | `knowledge, extensions` (`15s`/`30s`) | `pool_size=2, max_overflow=2` (max 4) | `4` |
| **`retrieval-service`** | `knowledge_rw` | `psycopg_pool` **(예외)** | `knowledge, extensions` (`15s`/`30s`) | `max_size=6` (`register_vector_async`) | `6` |
| **`mcp-server`** | `mcp_readonly` | SQLAlchemy 2.0 Async Core (`mcp_server/core/database.py`) | `ops` (`10s`/`30s`, VIEW 3종 전용) | `pool_size=2, max_overflow=2` (max 4) | `4` |
| **합계** | — | 전 엔진 `pool_timeout=5s, recycle=1800s, pre_ping=True, use_lifo=True, query_cache_size=200` | `public` 회수 + `ops.alembic_version` `42501` | PG `max_connections = 100` (가용 97슬롯) 대비 여유 확보 | **`30`** |

- **`migrations/runner.py` 단일 적용 진입점 계약**: PgBouncer를 우회하는 `MIGRATION_DB_DSN` 직접 연결에서 `pg_advisory_lock` 획득 → 레거시 v4.0 DB(`ops.schema_migrations('001_init.sql')` 존재, `ops.alembic_version` 미존재) 자동 `command.stamp("0001_v4_0_baseline")` → `asyncio.to_thread`로 동기 `NullPool` Alembic `command.upgrade("head")` (`connect` 훅 `SET statement_timeout = 0` + `commit()`, `begin` 훅 `SET LOCAL lock_timeout = '5s'`) → 별도 `autocommit=True, dict_row, prepare_threshold=None` 커넥션에서 `AsyncPostgresSaver.setup()` → `POST_MIGRATION_GRANTS_SQL` + `REVOKE ALL ON TABLE ops.alembic_version` (및 보존된 `ops.schema_migrations`) 순으로 부트스트랩합니다. (`migrations/versions/0001_v4_0_baseline.py`는 무수정 보존하고, `migrations/env.py`는 `OpsBase` 5개 슬라이스 모델을 명시 등록해 스키마 드리프트 0건을 유지합니다.)

---

### 4.3 이벤트 기반 CRUD ↔ Hybrid RAG 동기화 및 `rag.index.delete` 격리

```mermaid
flowchart LR
    Outbox["ops.domain_outbox (PENDING)"] -->|"Short Tx Claim -> PUBLISHING"| Relay["outbox-relay"]
    Relay -->|"Confirm: ops.knowledge.upsert"| Ex["Exchange: ops.knowledge.events (topic)"]
    Relay -->|"Confirm: ops.knowledge.delete"| Ex

    Ex -->|"ops.knowledge.upsert"| QUpsert["rag.index.upsert (Quorum, limit=5, prefetch=1)"]
    Ex -->|"ops.knowledge.delete"| QDelete["rag.index.delete (Quorum, limit=5, prefetch=8)"]

    QUpsert --> WorkerUpsert["rag-worker Upsert (Kiwi + Embed 16 + 32-Row Batch)"]
    QDelete --> WorkerDelete["rag-worker Delete (No ML, HoL Bypass)"]

    WorkerUpsert -.->|"Retry 1..4 (30s TTL)"| RUpsert["rag.index.upsert.retry"]
    WorkerDelete -.->|"Retry 1..4 (10s TTL)"| RDelete["rag.index.delete.retry"]
    RUpsert -.->|"DLX ''"| QUpsert
    RDelete -.->|"DLX ''"| QDelete

    QUpsert -.->|"DLX / Exhausted"| DLQ["rag.index.dlq (Quorum)"]
    QDelete -.->|"DLX / Exhausted"| DLQ
```

- **불변 논리 키 `source_key`와 `(source_version, op_rank)` 단조 정합성**:
  - `BOARD_POST`: `source_key = board_posts.id::text`, `source_version = board_posts.version`. `POLICY_DOC`: `source_key = policy_docs.doc_code`(삭제 후 재제정 시 `COALESCE(MAX(version), 0) + 1`).
  - `op_rank = 0` (`UPSERT`), `op_rank = 1` (`DELETE`). `rag-worker`는 4단계 파이프라인(Phase 1 stale 검사 → Phase 2 청킹·Kiwi → Phase 3 임베딩 → Phase 4 `pg_advisory_xact_lock` + `FOR UPDATE` + 구버전 비활성화 + **32행 분할 배치 UPSERT** + 상태 갱신)을 수행하며, 마지막 잔여 배치에는 `execution_options={"compiled_cache": None}`을 적용해 컴파일 캐시 팽창을 차단합니다.
  - 200KiB Outbox 상한은 트랜잭션 진입 전 본문 UTF-8 바이트 길이 사전 검사(`413`, DB 0-row)와 트랜잭션 내 `KnowledgeSyncEvent` 최종 직렬화 검사 이중으로 보장하고, `outbox-relay`는 발행 확인 후 `payload_json = NULL`(SQL NULL)로 TOAST 비대화를 방지합니다. 브로커 이관 실패 시 `nack(requeue=True)` 전 `0.5s` 지연을 두어 순단 핫루프를 막습니다.
- **2-Stage 3채널 Hybrid Search (`retrieval-service:8002`, `asyncio.timeout(14.5)`)**:
  1. **병렬 전처리**: `aembed_query`와 Kiwi 형태소 토크나이징을 `asyncio.gather()`로 병렬 실행.
  2. **Stage 1 (PostgreSQL Partial Index `WHERE is_active = TRUE` + RRF `k=60`, 전 모드 `SET LOCAL statement_timeout = '3s'`)**: `pgvector` HNSW(`relaxed_order`) + Kiwi `cong` `tsvector` GIN + `pg_bigm` GIN → 상위 `RERANK_TOP_K(12)` 후보 추출.
  3. **Stage 2 (`Infinity` Cross-Encoder Rerank + 잔여 예산 `< 1.0s` Fail-Closed)**: LiteLLM `ops-rerank` (`num_retries=0`) → `[0.0, 1.0]` Sigmoid 유한성 검증 및 역매핑 → `>= 0.35` 상위 `0~5`건 반환(0건 시 `NO_RELEVANT_DOCUMENTS`, 장애·예산 초과 시 `RAG_SERVICE_UNAVAILABLE` Fail-Closed).

---

### 4.4 5노드 LangGraph 상태 머신 및 경계 안전 슬라이딩 윈도우

```mermaid
flowchart TD
    START(("START")) --> Prep["prepare_turn (Reset turn state)"]
    Prep --> Reasoner["agent_reasoner (ops-chat + trim_conversation_window 8 turns)"]

    Reasoner -->|"read_tools under max_iter"| ExecRead["execute_read_tools (RAG / MCP Read, iter+1)"]
    Reasoner -->|"write_tools under max_iter"| ExecWrite["execute_write_tool (interrupt -> MCP Write, iter+1)"]
    Reasoner -->|"final_answer OR cap reached OR rag_unavailable"| Finalize["finalize_turn (Commit final AI + clear turn_messages)"]

    ExecRead -->|"has pending_write_calls"| ExecWrite
    ExecRead -->|"no pending_write_calls"| Reasoner

    Resume(("POST /api/v1/chat/resume")) -.->|"Command resume"| ExecWrite
    ExecWrite -->|"more pending_write_calls"| ExecWrite
    ExecWrite -->|"queue empty"| Reasoner

    Finalize --> END(("END"))
```

- **Bounded ReAct 가드레일**: 단일 채팅 별칭 `ops-chat` (`gemini/gemini-3.5-flash-lite`, 폴백 `gemini/gemini-3.1-flash-lite`, `reasoning_effort: low`), `max_iterations=3` & 동적 `compute_recursion_limit(max_iterations)` (`max(25, max_iterations * 4 + 10)`, 기본 `max_iterations=3` 기준 `25`; 상한 도달 시 `tools=[]` 폴백), Write 도구 1건 pop HITL(`interrupt()` 이전 부수효과 0, 결정적 SHA-256 `approval_id` 및 `X-Idempotency-Key`), 읽기 도구 다건 `asyncio.gather` 병렬 실행(입력·출처 순서 보존).
- **스트리밍 필터 및 SDK 경계 방어**: `LiteLLMChatOpenAI(max_retries=0, stream_usage=True, require_finish_signal=True)` + `**kwargs` 패스스루 + `httpx.Limits(max_connections=100, max_keepalive_connections=40)` + 4개 SDK 메서드 `inspect.signature` 계약 가드. `STREAMABLE_NODES` (`agent_reasoner`, `finalize_turn`)에서만 토큰을 방출하고 `tool_calls`/`tool_call_chunks` 동반 중간 텍스트 및 `thinking`/`reasoning`/`reasoning_content`/`redacted_thinking` 블록을 차단해 SSE 출력과 `ops.chat_audit_logs.content`를 일치시킵니다.
- **경계 안전 슬라이딩 윈도우 & 원문 보존**: `AsyncPostgresSaver` 체크포인터와 `ops.chat_audit_logs`에는 대화 원문을 그대로 보존하고, `agent_reasoner` 및 `finalize_turn` 폴백 호출 시점에만 `trim_conversation_window(messages, max_turns=8)`를 적용합니다. `HumanMessage` 인덱스를 기준으로 절단해 선행 `SystemMessage`, `AIMessage(tool_calls)` + 후속 `ToolMessage` 쌍, 진행 중인 마지막 턴/HITL 상태를 절대 분리하지 않습니다.

---

### 4.5 분산 스레드 락, 90s Graceful Shutdown (`73s < 90s`), `GET /metrics` 및 비침투 관측 범위

- **`RedisThreadLock` (`EVALSHA` Lua CAS, `120s` TTL) & SSE Keepalive**: Redis `db 0`(`lock:thread:{thread_id}`)에서 `register_script()` 기반 `EVALSHA` Lua CAS(`SET NX PX 120000` + owner 검증 `DEL`, `NOSCRIPT` 자동 복구)로 스레드 동시성을 직렬화합니다. `app/ops/api/chat/sse.py`는 `{active_get, cancel_wait_task, stream_task}` 3종 태스크만 감시하며 15초 `: keepalive\n\n` 전송 시 큐 읽기 `get_task`를 취소하지 않아 프레임 유실 경합을 차단하고, 완료/연결 끊김/드레인 종료 시 `LockReleasingStreamingResponse`가 `release_lock_bounded()`로 락을 즉시 해제합니다.
- **PID 1 및 90s Graceful Shutdown 비중첩 예산 (`73s < 90s`)**:
  ```text
  0s       5s                                        60s       65s       68s       73s            90s
  |--------|-----------------------------------------|---------|---------|---------|--------------|
   lame_duck SSE Active Stream Drain (55s max)        Uvicorn   obs.      Pools     Safety         SIGKILL
   (5s:      (at timeout set sse_cancel_event,        SSE buf   shutdown  Dispose   Margin
   /ready503  emit server_shutdown & unlock)          (5s)      (3s       (5s:      (17s; cap 85s)
   socket                                                       daemon    LG||SA)
   open)                                                        thread)
  ```
  - *(총 73s = `lame_duck_timeout_sec(5s)` + `sse_drain_timeout_sec(55s)` + Uvicorn SSE 버퍼(`5s`) + Langfuse 데몬 종료 상한(`3s`) + 풀/클라이언트 정리 상한(`5s`) <= `85s` 예산 상한 < `90s` `stop_grace_period`. `Langfuse(..., timeout=5, tracer_provider=TracerProvider(shutdown_on_exit=False))` + 3초 `daemon=True` 스레드 격리로 Langfuse 블랙홀 장애 시에도 OTel `atexit` 이중 플러시 행 없이 정상 종료합니다.)*
- **Prometheus `GET /metrics` (격리 `CollectorRegistry`, 8종 지표)**:
  - Gauge: `api_active_sse_connections`
  - Counter 4종: `api_http_requests_total`(라우트 템플릿 정규화 / `"__unmatched__"`), `api_rag_unavailable_total`, `api_db_pool_exhausted_total`, `api_lock_backend_unavailable_total`
  - Histogram 3종: `api_http_request_duration_seconds`(REST, 최대 15s 버킷, `/metrics` 및 SSE 엔드포인트 제외), `api_sse_stream_duration_seconds`(실제 개시된 SSE 스트림 수명, 최대 90s 버킷), `api_sse_ttft_seconds`(최초 `token` 방출 지연, 최대 30s 버킷)
- **비침투 관측 범위 (`sse.py` 진입점 1곳 Langfuse v5 어댑터 + 전 서비스 `X-Trace-Id` 로그 상관관계)**:
  - `api`: `ObservabilityManager.trace_span()`이 `app/ops/api/chat/sse.py`의 `_produce_graph_stream()` 진입점 1곳에서 W3C 32-hex `trace_id` 하위에 루트 Span(`chat_stream`/`chat_resume`)을 열고 `LiteLLMAwareCallbackHandler`를 LangGraph `callbacks`로 전달해 `response.model_copy(deep=True)` 기반 실제 모델명 귀속과 LLM Generation을 자동 기록합니다. 비즈니스 노드·RAG/MCP 클라이언트 내 수동 `observed_span` 호출은 `0건`입니다.
  - 전 5개 서비스(`api`, `retrieval-service`, `outbox-relay`, `rag-worker`, `mcp-server`): 모든 HTTP·RabbitMQ 경계에서 W3C 32-hex `X-Trace-Id`를 전파하고 `structlog` JSON 로그(`trace_id` 필드)로 상관관계를 연결합니다.

---

## 5. 리스크, 장애 모드, 보안 위협 모델 및 확장 임계선 (Risks, Failure Modes & Scaling Limits)

### 5.1 보안 위협 모델 및 완화 전략

| 위협 시나리오 | 영향도 | 구현된 완화 전략 |
| :--- | :---: | :--- |
| **교차 스키마 DB 권한 침범 및 마이그레이션 테이블 노출** | 높음 | `ops_api_rw`(`ops`), `knowledge_rw`(`knowledge, extensions`), `mcp_readonly`(`ops` 활성 VIEW 3종 전용) 3 Role 물리 격리, `public` 회수, `ops.alembic_version`(및 레거시 `ops.schema_migrations`) 3 Role 전원 `REVOKE ALL` (`SQLSTATE 42501`) |
| **구조화 로그 시크릿·DSN 자격증명 누출** | 높음 | `app/shared/runtime/logging.py` 및 `mcp_server/core/logging.py` `McpJsonFormatter`의 대소문자 무관 재귀 민감 키 마스킹 + 문자열·예외 내 DSN 자격증명 치환(`"[REDACTED]"`) |
| **스레드 IDOR 및 HITL 무단 승인** | 높음 | 분산 락 획득 전 체크포인트 `metadata["user_id"]` 및 `ops.chat_audit_logs.user_id` 이중 소유권 검증(`403`), `X-User-Id` 길이(`<= 64`)·제어문자 검증(`400`) |
| **간접 프롬프트 인젝션 → 타인 사번 조회** | 높음 | `get_employee_profile` LLM 스키마에서 `emp_code` 제거 및 서버 측 `user_id` 강제 주입, `<untrusted_retrieved_data>` 격리 및 `</untrusted_retrieved_data>` 닫는 태그 이스케이프 |
| **Webhook SSRF 및 임의 URL 호출** | 높음 | `channel_key` allowlist Enum(`general_affairs`, `ops_alert`) 강제, `mcp-server` 공유 `httpx.AsyncClient` `follow_redirects=False`, 5s 타임아웃, SHA-256 `X-Idempotency-Key`, HITL 필수 |
| **내부 서비스 무단 호출 및 프로덕션 개발 시크릿 잔존** | 높음 | `INTERNAL_API_TOKEN`, `MCP_API_TOKEN`, `LITELLM_MASTER_KEY`, `ADMIN_API_KEY`; `APP_ENV=production` 시 `DEFAULT_USER_ID` 폴백·`ALLOW_EVAL_SEARCH_MODE=true`·공백/`dev-` 시크릿·무인증 평문 `redis://` 기동 차단 및 JSON 로그 강제; 비루트 `appuser(10001)` + `SecurityHeadersMiddleware` |

#### 포트폴리오 공개 노출 정책 및 실서비스 Ingress 차단 경계 (`APP_ENV=production`)

- **포트폴리오 라이브 데모 의도적 공개 경로**: 본 레퍼런스 저장소는 공개 포트폴리오 데모·API 탐색·관측성 시연을 위해 `APP_ENV=production`에서도 앱 레벨에서 `/`, `/docs`, `/redoc`, `/openapi.json`, `/metrics`, `/api/v1/rag/sync-status`, `GET /api/v1/posts`, `GET /api/v1/policies`를 **의도적으로 오픈 유지**합니다(단, 쓰기 변경 `POST/PUT/DELETE /api/v1/posts` 및 `POST/DELETE /api/v1/policies`는 `X-Admin-Key` 필수). Swagger/ReDoc UI 동작을 보장하기 위해 `SecurityHeadersMiddleware`는 `/docs`, `/docs/oauth2-redirect`, `/redoc` 경로에 한해 엄격한 `script-src 'self'` CSP를 예외 처리하고, 나머지 경로에는 `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer`, 엄격한 CSP를 적용합니다.
- **실서비스 사내망/상용 배포 시 필수 Ingress · 리버스 프록시 차단 경계**:
  1. **관측·동기화·API 문서 차단**: 외부 공개용 L7 Ingress / Reverse Proxy(Nginx, Envoy, ALB/Ingress Controller)에서 **`/metrics`**, **`/docs`**, **`/redoc`**, **`/openapi.json`**, **`/api/v1/rag/sync-status`**를 외부 인터넷 경로에서 차단하고, `/metrics`는 클러스터 내부 Prometheus 스크랩 CIDR / `NetworkPolicy`로만 허용합니다.
  2. **콘솔 및 읽기 API 보호**: **`/`**, **`GET /api/v1/posts`**, **`GET /api/v1/policies`** 및 모든 `/api/v1/*` 트래픽 앞단에 사내 SSO/OIDC Auth Proxy 또는 VPN/Internal Ingress를 배치해 인증된 임직원만 접근하도록 제한하고, L7 Rate Limiting을 적용합니다.
  3. **신원 헤더 신뢰 경계 전환**: `DEFAULT_USER_ID=""`로 기동한 상태에서 신뢰할 수 있는 인증 게이트웨이가 서명 검증 후 `X-User-Id`를 주입하거나, `app/ops/api/core/auth.py`의 `get_current_user`를 OIDC/JWT 검증 구현으로 교체합니다.

### 5.2 주요 장애 모드 및 복구 동작

| 장애 모드 | 영향 범위 | 완화 · 복구 동작 |
| :--- | :--- | :--- |
| **주 LLM `429/503/504` (Pre-Stream) / Mid-Stream 단절** | 단일 채팅 턴 | Pre-Stream은 `ops-chat` → `ops-chat-fallback` 자동 전환 + `response_metadata["litellm_model_name"]` 귀속; Mid-Stream 조기 EOF는 `require_finish_signal=True`로 감지해 `event: error (stream_interrupted, retryable=true, partial=...)` 반환 |
| **`Infinity` 또는 `retrieval-service` 전면 장애 / 타임아웃** | RAG 검색만 중단 | `api /ready 200`·일반 채팅·MCP RDB 정상 유지; `retrieval-service` `asyncio.timeout(14.5)` + `statement_timeout='3s'` + 잔여 예산 `< 1.0s` Fail-Closed → `RAG_SERVICE_UNAVAILABLE` 및 `api_rag_unavailable_total` 증가 |
| **RabbitMQ 장애 또는 대량 `UPSERT` 백로그 중 삭제** | 색인 지연 (CRUD 정상) | `outbox-relay` 2단계 클레임·배치 `PENDING` 반납·`1s→15s` 지수 백오프; `rag-worker` 이관 실패 `0.5s` 지연 `nack`; `DELETE`는 `rag.index.delete` 전용 큐·독립 채널로 `<= 5s` 내 ML 없이 비활성화 |
| **Redis 장애 또는 락 경합** | 채팅 쓰기만 차단 | `api /ready 200` 유지; 진입은 `503 (lock_backend_unavailable)`, 동일 스레드 동시 요청은 Lua CAS로 `409 (thread_locked)`, 완료/끊김 시 `release_lock_bounded()` 해제(미해제 비정상 종료 시 `120s` TTL 만료 회수) |
| **PG 커넥션 풀 포화 / `api` 파드 `SIGTERM`** | 요청 지연 / 활성 SSE | HTTP 시작 전 `503 (db_pool_exhausted, Retry-After: 5)` + 메트릭, SSE 개시 후에는 SSE `error` 이벤트 + 메트릭; `SIGTERM` 시 `73s < 90s` 드레인(`lame_duck 5s + SSE 55s + Uvicorn 5s + obs 3s 데몬 + pools 5s`) |
| **Langfuse 미설정/장애 또는 운영 DDL 락 경합** | 관측 중단 / 마이그레이션 대기 | Langfuse 전 경계 fail-open No-Op + 5s HTTP 타임아웃 + 3s 데몬 종료 격리; Alembic `begin` 훅 `SET LOCAL lock_timeout = '5s'`로 DDL 장기 잠금 차단 |

### 5.3 로컬-운영 패리티 및 확장 임계선 (Scaling Limits)

- **코드 무분기 패리티**: 로컬 10컨테이너 Compose(`< 6.5GiB` RAM)와 운영 Kubernetes 배포 간 5개 앱 서비스 코드는 분기 없이 동일하게 동작하며, 운영 전환 시 PgBouncer(Role별 풀링), 물리 분리 Redis(`redis-lock` `noeviction` vs `redis-gateway` `volatile-lru`), 분리 LiteLLM(`litellm-llm` vs `litellm-ml`), 분리 `Infinity`(`infinity-embed` vs `infinity-rerank`), 멀티타깃 `Dockerfile`을 환경변수·YAML·매니페스트만으로 연결합니다.
- **확장 임계선**: 이벤트 크기 `> 200KiB` 필요 시 S3 Claim-Check 전환, CPU `Infinity` 동시 RAG `~3~5 QPS` 또는 p95 `2.0s` 초과 시 GPU 노드풀 전환, 활성 청크 `10만~50만 건` 또는 WAL 경합 심화 시 `KNOWLEDGE_DB_DSN` 물리 분리 및 `HybridRetriever` `Protocol` ParadeDB/OpenSearch 교체, `retrieval-service` 3레플리카 이상 확장 시 Kiwi `sbg`/사이드카 분리, 브로커 팬아웃 확장 시 `EventPublisher`/`EventConsumer` `Protocol` AWS SNS+SQS 어댑터 교체.

---

## 6. 정량 검증 실측 요약

### 6.1 현행 검증 게이트 실측 (3단계 뺄셈 리팩토링 후)

- **정적 분석 · 포맷 · 타입 · 락 체크**:
  - `uv run ruff check .` → 오류 **0건** (`C901 <= 15` & 보안 린트 포함)
  - `uv run ruff format --check .` → 오류 **0건**
  - `uv run mypy app mcp_server migrations scripts` → 오류 **0건**
  - `scripts/` 다이어트: **11파일 1,767줄** (Hybrid RAG 정량 검색 평가 전용 `scripts/eval_benchmark.py` + `scripts/eval/*`, `seed_data.py`, `prepare_infinity_onnx.py`, `_common.py`)
- **자동화 테스트 게이트 (총 `196` 케이스)**:
  - **Python 단위 테스트 (`uv run pytest tests/unit`)**: **`149 passed`** (`0 warnings`, `tests/unit` 14개 모듈, 5개 서비스 import 격리 + `ops/api`·`knowledge/api` 슬라이스 간 격리 AST + 전 서비스 계층 SRP 경계 AST + 0바이트 `__init__.py`·구 경로 제거 불변식 + Alembic 메타데이터 검증 포함)
  - **프론트엔드 정적 ES Module 테스트 (`node --test tests/frontend/*.test.mjs`)**: **`15 passed`** (`tests/frontend` 3개 모듈, `innerHTML` 0건·200KiB JSON 봉투·SSE 3.5절 계약 검증)
  - **통합 테스트 (`POSTGRES_HOST_PORT=5433 LITELLM_HOST_PORT=4001 uv run pytest tests/integration -m "not live_llm and not infra_chaos"`)**: **`30 passed`** (특수 통합 테스트 `infra_chaos 1` + `live_llm 1` 포함 총 32건, `multi_replica` 마커 제거)

### 6.2 Hybrid RAG 3모드 정량 검색 기준선 (v4.1 실측 기록)

> *(실측 환경: Apple Silicon macOS `Darwin/arm64`, 10컨테이너 Docker Compose 스택, `POSTGRES_HOST_PORT=5433`, `LITELLM_HOST_PORT=4001`, 2026-12-22)*

- **Hybrid RAG 3모드 검색 비교 (`scripts/eval_benchmark.py`, `data/eval_golden_set.json` 20문항 × 5버킷)**: **PASS**
  - `hybrid_rerank`: **`Hit@5 = 1.0000`**, **`MRR = 1.0000`**, **`MultiDocAll@5 = 1.0000`**, **`Negative Abstention = 100.0%` (4/4)**, 평균 지연 `1410.7ms`
  - `vector`: `Hit@5 = 1.0000`, `MRR = 0.9688` (`exact_clause_code` `0.875`), `Negative Abstention = 0.0%` (0/4), 평균 지연 `66.4ms`
  - `lexical`: `Hit@5 = 1.0000`, `MRR = 0.9688` (`pure_semantic` `0.875`), `Negative Abstention = 0.0%` (0/4), 평균 지연 `10.6ms`
- **컨테이너 자원 예산 & JSON 로그 무결성 (v4.1 Gate 4 실측 기준)**:
  - 10컨테이너 RAM 합계 `4.8458 GiB` (`< 6.5 GiB`), `infinity` 피크 `2.345 GiB` (`< 4.0 GiB`), 워밍 기동 `7.653s` (`< 60s`), `RERANK_TOP_K=12` p95 `1.4209s` (`< 2.0s`).
  - 5개 앱 서비스(+`migration`) 전 라인 100% 유효 JSON 로그, 시크릿·`.env` 노출 `0건`.

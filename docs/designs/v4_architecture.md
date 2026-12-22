# `ai-agent-ops-flow` v4.0 아키텍처 설계 문서

*   **Author:** sangjaeoh
*   **Status:** Implemented
*   **Date:** 2026-12-16
*   **Last Synchronized:** 2026-12-21
*   **Companion Specs (v4.0):** [architecture.md](../architecture.md), [implementation-plan.md](../implementation-plan.md), `migrations/001_init.sql` *(v4.1에서 Alembic `0001_v4_0_baseline`으로 대체)*

---

## Overview

`ai-agent-ops-flow`는 사내 워크스페이스 운영 허브(게시판 `board_posts`, 버전 관리 규정집 `policy_docs`, 직원 정형 RDB `employees`, 외부 공휴일 조회·담당팀 알림 Webhook MCP 도구)를 대상으로 CRUD ↔ Hybrid RAG 정합성, 3중 Bounded 에이전트 가드레일(2-Tier 라우팅, `max_iterations`, Write 도구 HITL), 영속 메모리 및 State 압축을 정량 벤치마크로 검증하는 AI 에이전트 백엔드 레퍼런스 아키텍처입니다.

본 문서는 기존 v3.0 정본의 도메인 기능, LangGraph 상태 머신, HITL 승인 흐름, 장기 기억·압축 규칙, 5-버킷 정량 벤치마크를 계승하여 **v3.0(2컨테이너: `postgres`, `api`) → v4.0(10컨테이너 이벤트 기반 도메인 분리)** 전환을 설계·구현·검증(Phase 1~5 완료)한 아키텍처 설계 정본입니다. v4.0은 다음 세 가지 구조적 전환과 이벤트 기반 도메인 분리를 구현합니다.

1.  **모든 AI 호출의 LiteLLM Proxy 단일 경유**: `api`는 벤더 중립 `ChatOpenAI` 클라이언트와 논리 별칭(`ops-fast`, `ops-main`)만 호출하고, 멀티 벤더 전환 및 Pre-Stream `429/503/504` 자동 폴백은 Config-Only + Redis 모드의 LiteLLM Proxy로 일원화합니다.
2.  **임베딩·리랭킹의 자체 호스팅 `Infinity` 분리**: `api` 프로세스 내부의 레거시 로컬 PyTorch/ONNX 추론(`app/rag/ml_models.py`, v4.0 Phase 2-A에서 삭제 완료)을 제거하고, 사전 양자화 INT8 ONNX 캐시 기반 `Infinity`(`BAAI/bge-m3`, `BAAI/bge-reranker-v2-m3`)를 LiteLLM Proxy 뒤에 배치합니다.
3.  **Stateless HPA `api` 수평 확장 및 10컨테이너 이벤트 기반 도메인 분리**: 운영 Kubernetes HPA 다중 레플리카를 기본 설계 기준으로 삼고, 단일 PostgreSQL 17 내부의 `ops` 스키마와 `knowledge` 스키마 간 교차 접근을 금지합니다. 로컬 Apple Silicon M1(16GiB RAM) 환경에서는 10컨테이너(`postgres`, `redis`, `rabbitmq`, `litellm`, `infinity`, `api`, `outbox-relay`, `rag-worker`, `retrieval-service`, `mcp-server`) 전체를 `< 6.5GiB` RAM 예산 내에서 기동해 운영 도메인 경계와 무분기 코드 경로를 검증합니다.

## The Problem

기존 v3.0 Phase 1~2(2컨테이너) 구현을 다중 레플리카 운영 환경과 멀티 벤더 AI 게이트웨이 요구사항에 적용할 때 네 가지 구조적 한계가 드러났습니다.

1.  **API 서버의 수평 확장 불가 (`api` 프로세스 내 ML 적재 + 인프로세스 상태 결합)**:
    *   기존 v3.0 `api` 프로세스가 로컬 ONNX 싱글톤(`app/rag/ml_models.py`, 3~4GiB RAM), 인프로세스 Outbox 워커(`app/rag/outbox_worker.py`), 프로세스 로컬 스레드 락(`app/core/locks.py`)을 함께 보유해 `uvicorn --workers 1`에 묶여 있었습니다.
    *   레플리카를 2개 이상 늘리면 레플리카마다 3~4GiB ML 메모리가 중복 점유되고, 동일 `thread_id` 동시 요청 직렬화가 깨지며, Outbox 소비 경합이 발생합니다. 또한 ML 초기화 실패나 장애 시 `/ready`와 `/api/v1/chat/stream`이 `503`을 반환해 단순 채팅과 RDB 조회까지 함께 중단됩니다.
2.  **LLM 벤더 강결합과 SDK 경계 장애 내성 부재**:
    *   `api`가 `ChatGoogleGenerativeAI`를 직접 호출하므로 프로바이더 전환이나 `429/503/504` 응답 시 자동 폴백을 앱 코드 수정 없이 수행할 수 없습니다.
    *   LiteLLM을 도입하더라도 Gemini 특유의 `thought_signature` 접미사(`__thought__`)로 인한 `tool_call['id']` 변동·40자 초과, 스트리밍 중 Langfuse v5의 실제 폴백 모델명 누락, 이중 재시도, `reasoning_content` 사용자 노출, Mid-Stream 단절을 정상 완료로 오인하는 SDK 경계 결함을 통제하지 않으면 HITL 승인과 비용 귀속이 깨집니다.
3.  **`ops` 도메인과 `knowledge` 검색 도메인 간 스키마 결합 및 비동기 이벤트 정합성 결함**:
    *   기존 v3.0 코드베이스는 `api`가 `board_posts`/`policy_docs`와 `rag_chunks`/`rag_sync_outbox`를 동일 `public` 스키마·단일 DB Role(`app_rw`)로 접근하고, `DELETE` 시 API 요청 트랜잭션이 `rag_chunks`를 직접 비활성화했습니다.
    *   단순히 이벤트를 비동기로 분리하면 `policy_docs`가 개정마다 새 물리 PK를 발급하고 기존 삭제 경로가 `version`을 증가시키지 않는 구조 때문에 오래된 `UPSERT`가 `DELETE`를 덮어쓰는 역전 버그가 발생하며, 대량 `UPSERT`나 `Infinity` 장애 뒤에 `DELETE`가 막히는 Head-of-Line 블로킹이 생깁니다.
4.  **다중 인스턴스 운영 안전장치 부재 (PgBouncer, 분산 락, 종료 드레인)**:
    *   기존 v3.0 `create_app_pool`(`app/core/database.py`)은 스타트업 `options`와 기본 prepared statement(`prepare_threshold=5`)에 의존해 PgBouncer Transaction Pooling 환경과 호환되지 않았습니다.
    *   다중 레플리카 롤링 배포나 HPA 스케일 인 시 진행 중인 SSE 스트림, 백그라운드 프로필 추출, 스레드 락 해제를 종료 유예 시간 안에 순서대로 정리하는 메커니즘이 없어 강제 종료 단절과 좀비 락(`409`)이 발생합니다.

v4.0은 ML 추론·AI 게이트웨이·이벤트 중계·색인 워커·하이브리드 검색·MCP 도구를 네트워크 및 DB Role 경계로 분리하고, 분산 락·단조 버전 정합성·PgBouncer 무분기 호환·90s 종료 드레인 예산을 설계 계약으로 고정해 위 네 가지 문제를 해결합니다.

## Goals

### 1. LiteLLM Proxy 단일 AI 게이트웨이

*   모든 LLM 호출(`ops-fast`, `ops-main`), 임베딩 호출(`ops-embed`), 리랭킹 호출(`ops-rerank`)이 Config-Only + Redis 모드의 LiteLLM Proxy를 단일 경유합니다.
*   Pre-Stream `429/503/504` 응답 시 게이트웨이 라우팅 규칙에 따라 대체 모델로 자동 폴백하며, Mid-Stream 단절은 재시도 없이 구조화된 스트림 오류(`retryable`, `partial` 포함)로 종료합니다.
*   단일 Langfuse v5 OTel 파이프라인이 스트리밍·폴백 상황에서도 별칭이 아닌 실제 호출 모델명과 토큰 비용을 귀속합니다.

### 2. Stateless HPA `api` 및 다중 레플리카 운영 계약

*   `api` 컨테이너에서 로컬 PyTorch/ONNX 추론 의존성을 제거하고, 2개 이상 레플리카 동시 기동 시에도 동일 `thread_id` 동시 요청을 `409 Conflict`로 차단하며 동시 승인 중복 실행을 막고 Webhook 호출에 결정적 `X-Idempotency-Key`를 부여합니다.
*   앱과 DB 커넥션 풀을 코드 분기 없이 운영 PgBouncer Transaction Pooling과 호환되게 구성하고, 스키마 DDL과 LangGraph 체크포인터/스토어 초기화는 PgBouncer를 우회하는 직접 마이그레이션 연결로 실행합니다.
*   `api`에 경량 `GET /metrics`(활성 SSE 연결 수 등 최소 지표)를 노출하고, PID 1 시그널 처리와 90s 종료 유예 예산(`내부 80s < 90s`)으로 롤링 배포·스케일 인 시 진행 중인 요청을 순서대로 마감합니다.

### 3. 자체 호스팅 `Infinity` ML 분리 및 Fail-Closed 장애 격리

*   사전 양자화 INT8 ONNX 캐시를 호스트 마운트로 준비해 서빙 `Infinity`가 읽기 전용으로 기동하도록 분리합니다(운영 K8s는 임베딩·리랭킹 서비스 분리, 로컬은 단일 컨테이너 통합).
*   임베딩은 벡터 공간 호환성을 위해 타 모델 폴백을 금지하고, 리랭커는 `0.35` 기권 컷오프 일관성을 위해 클라우드 리랭커를 사용하지 않습니다.
*   로컬 M1(16GiB RAM) 자원·지연 예산(`Non-Functional Requirements` 기준)을 충족합니다.
*   `Infinity` 또는 `retrieval-service` 전면 장애 시 RAG 도구는 `NO_RELEVANT_DOCUMENTS`와 구분되는 `RAG_SERVICE_UNAVAILABLE` 전용 시그널로 Fail-Closed 동작하며, `api` `/ready`와 단순 채팅·MCP RDB 경로는 정상 유지합니다.

### 4. 10컨테이너 이벤트 기반 도메인 분리 및 정량 검증 계승

*   단일 PostgreSQL 17 내에서 `ops`, `knowledge`, `extensions`, `mcp_readonly` 권한 경계를 강제해 `ops`와 `knowledge` 간 교차 스키마 접근을 차단합니다.
*   Transactional Outbox → 중계 워커 → 메시지 브로커(`DELETE` 전용 큐 포함) → 색인 워커(불변 논리 키 및 단조 버전 비교) → 독립 검색 서비스 경로로 CRUD ↔ RAG 최종 일관성을 보장합니다.
*   v3.0 3대 정량 벤치마크([architecture.md](../architecture.md#21-goals))와 v4.0 4대 신규 검증 기준(LiteLLM 폴백·모델 귀속, 로컬 10컨테이너 자원·지연·Fail-Closed, 2-레플리카 분산 락·90s 드레인, `ops`/`knowledge` 교차 스키마 접근 차단·`rag.index.delete` 전용 큐·BFF 동기화 상태 조회)을 모두 통과합니다.

## Non-Goals

*   **`api` 애플리케이션 내부 `X-User-Id` Rate Limiter 구현**: 미인증 평문 헤더 기반 제한은 우회가 가능하고 인메모리 구현은 Stateless HPA와, Redis 저장은 "Redis 용도 2종 고정" 원칙과 충돌합니다. AI 비용 방어는 LiteLLM Proxy 별칭별 RPM/TPM 상한으로, HTTP 요청 RPM 제한은 운영 L7 Ingress/API Gateway 책임으로 일원화합니다.
*   **BFF 내 브로커 큐 깊이 조회·별도 이벤트 이력 테이블·정리 CLI 구현**: 읽기 전용 검색 서비스(`retrieval-service`)가 브로커 관리 API를 조회하지 않으며, 큐·DLQ 깊이는 로컬 RabbitMQ UI(`15672`)와 운영 브로커 모니터링에서 직접 확인합니다. 문서별 동기화 상태는 유계 테이블 `knowledge.source_sync_state`에 통합하고, 비활성 데이터 정리는 운영 SQL 가이드로 제공합니다.
*   **미검증 클라우드 브로커 구현체(`aws_sns_sqs.py`) 및 커스텀 DLQ 리플레이 CLI 구현**: v4.0은 브로커 추상 `Protocol`과 `RabbitMQ` 구현만 작성하며, AWS SNS+SQS 어댑터 구현과 자동화 리플레이 도구는 운영 확장 시점에 추가합니다(로컬 DLQ 재처리는 RabbitMQ UI/Shovel 사용).
*   **Prometheus/Grafana 모니터링 서버 스택 구축**: 대시보드·알람 서버 배포는 후속 운영 확장 범위로 분리하고, v4.0은 `api` 경량 `GET /metrics` 노출까지만 포함합니다.
*   **로컬 Docker Compose 내 로드밸런서(Ingress/Nginx) 및 PgBouncer 컨테이너 탑재**: 로컬 RAM 예산(`< 6.5GiB`)을 지키기 위해 탑재하지 않으며, 앱과 DB Role 설정이 운영 LB·PgBouncer 뒤에 코드 분기 없이 배치되도록 구성합니다.
*   **LiteLLM PostgreSQL DB 모드 및 이중 Langfuse 로깅**: 가상키·예산 UI용 DB 마이그레이션과 LiteLLM 측 Langfuse 콜백은 중복 Span과 DB 풀 압박을 피하기 위해 제외합니다.
*   **S3/MinIO 기반 대용량 Claim-Check 스토리지 구축**: 11번째 스토리지 컨테이너나 역방향 HTTP 순환 의존을 만들지 않기 위해 제외하고, 이벤트 페이로드 UTF-8 `<= 200KiB (204,800 bytes)` 상한 검증(`413`)으로 대체합니다.
*   **정식 OIDC/OAuth2·RBAC 서버, 전용 SPA 프론트엔드, Self-Hosted Langfuse 스택, 시맨틱 에피소드 벡터 메모리**: v3.0 비목표([architecture.md](../architecture.md#22-non-goals))를 유지합니다.

## Critical User Journeys (CUJs)

### CUJ 1: 경량 Fast-Path 라우팅 및 Pre-Stream 자동 폴백

*   **Given**: 10컨테이너 스택이 기동되어 있고, `api`는 벤더 중립 클라이언트로 LiteLLM Proxy의 논리 별칭(`ops-fast`, `ops-main`)만 호출하며, `ops-fast` 주 프로바이더가 일시적으로 `429` 또는 `503`을 반환하는 상황입니다.
*   **When**: 사용자가 *"안녕하세요, 무엇을 도와줄 수 있나요?"* 같은 단순 인사 질의를 채팅 스트림 API로 전송합니다.
*   **Then**: LiteLLM Proxy가 Pre-Stream 단계에서 설정된 폴백 모델로 자동 전환해 응답하고, `api`는 RAG·MCP 도구 바인딩 및 `summarize_and_prune` 실행을 생략한 채 SSE 토큰을 스트리밍합니다(기존 세션에 `running_summary`나 `profile_memories`가 존재하면 `build_simple_system_prompt()`가 선택적으로 주입해 응답 일관성을 유지). Langfuse v5 OTel 트레이스에는 별칭(`ops-fast`)이 아닌 실제 호출된 폴백 모델명과 토큰 사용량이 기록됩니다.

### CUJ 2: 동적 CRUD 생성·개정·삭제 → 이벤트 기반 Hybrid RAG 동기화 및 BFF 상태 조회

*   **Given**: `ops` 도메인과 `knowledge` 도메인의 DB 권한이 상호 격리되어 있고, 중계 워커·메시지 브로커·색인 워커·검색 서비스·`Infinity`가 기동 중입니다.
*   **When**: 관리자가 규정집(`POL-EXPENSE`)을 새 버전으로 개정하고, 공지 게시판 글을 생성한 뒤 삭제합니다(페이로드 UTF-8 `<= 200KiB`). 대량 `UPSERT` 작업이 메인 큐에 쌓인 상태에서 삭제가 발생합니다.
*   **Then**: `api`는 `ops` 트랜잭션 안에서 원본 테이블과 Outbox 이벤트만 기록하고 즉시 응답합니다.
    *   중계 워커가 이벤트를 발행하면 삭제 이벤트는 전용 큐(`rag.index.delete`)를 통해 `UPSERT` 백로그나 `Infinity` 지연에 막히지 않고 5s 이내에 색인에서 비활성화됩니다.
    *   색인 워커는 논리 문서별 단조 순서 비교로 구버전 역전을 차단하며, 사용자는 BFF 동기화 상태 API(`GET /api/v1/rag/sync-status`)로 Outbox 잔여 건수와 문서 동기화 집계를 확인한 뒤 Hybrid RAG 질의에서 최신 규정과 비삭제 게시글만 인용된 답변을 받습니다.

### CUJ 3: 다중 레플리카 `api` 환경의 MCP + HITL 승인, 동시성 제어 및 90s Graceful Drain

*   **Given**: `api` 레플리카 2개가 분산 스레드 락과 독립 무상태 MCP 서버에 연결되어 실행 중이며, 사용자가 *"내 잔여 연차와 다음 주 공휴일 제외 차감 일수를 계산하고 총무팀에 사전 안내 알림을 보내줘"*를 요청해 HITL 승인 대기 상태에 진입했습니다.
*   **When**: (a) 클라이언트가 동일 `thread_id`로 두 레플리카에 동시에 승인 재개 요청을 전송하거나, (b) SSE 스트리밍이 진행 중인 레플리카 1에 `SIGTERM`(롤링 배포 또는 HPA 스케일 인)이 전달됩니다.
*   **Then**: (a) 분산 락을 획득한 단일 레플리카만 HITL 재개와 결정적 `X-Idempotency-Key` 기반 Webhook 호출을 실행하고, 경합 요청은 즉시 `409 Conflict`를 받습니다. 락 소유권을 상실하거나 갱신이 실패하면 실행 중인 레플리카는 스트림을 즉시 취소하고 `event: error (lock_lost)`를 전송합니다. (b) `SIGTERM`을 받은 레플리카 1은 즉시 `/ready`를 `503`으로 전환해 신규 트래픽을 차단하고, 90s 종료 유예 예산 안에서 진행 중인 SSE 스트림, 백그라운드 프로필 추출, 락·커넥션 풀 정리를 마친 뒤 종료합니다.

### CUJ 4: `Infinity` 전면 장애 시 Fail-Closed 격리 및 비-RAG 경로 가용성 유지

*   **Given**: 10컨테이너가 정상 실행 중이던 상태에서 `infinity` 컨테이너가 중지되거나 네트워크 단절이 발생했습니다.
*   **When**: (a) 일반 사용자가 단순 대화 또는 RDB 연차 조회 질의를 전송하고, (b) 다른 사용자가 사내 규정 검색이 필요한 RAG 질의를 전송합니다.
*   **Then**: `api` `/ready`는 ML·검색 서비스 상태를 검사하지 않으므로 `200 OK`를 유지하고, 단순 대화와 MCP RDB 조회는 중단 없이 완료됩니다. 반면 RAG 도구는 검색 서비스 실패 시 임베딩·리랭킹 우회나 허위 `NO_RELEVANT_DOCUMENTS` 대신 `RAG_SERVICE_UNAVAILABLE` 전용 시그널을 반환해, 에이전트가 불필요한 재시도와 근거 없는 응답을 억제하고 "사내 문서 검색 서비스 일시 장애"를 사용자에게 안내합니다.

## Technical Plan (Architecture)

### 1. 전체 10컨테이너 시스템 아키텍처 및 패키지 경계

```mermaid
flowchart LR
    Client["Client / Test Console / Swagger"]

    subgraph OpsDomain["Ops Domain (Role: ops_api_rw, Schema: ops)"]
        API["api:8000 (FastAPI + LangGraph + BFF + /metrics)"]
        Relay["outbox-relay (2-Phase Claim + Confirm)"]
    end

    subgraph ToolDomain["MCP Tool Domain (Role: mcp_readonly, Schema: ops VIEWs)"]
        MCP["mcp-server:8001 (FastMCP stateless_http)"]
    end

    subgraph KnowledgeDomain["Knowledge Domain (Role: knowledge_rw, Schema: knowledge + extensions)"]
        Worker["rag-worker (Chunk + Kiwi + Atomic Swap)"]
        Retrieval["retrieval-service:8002 (3-Ch RRF + Rerank + Sync API)"]
    end

    subgraph AIGateway["AI Gateway and Local ML"]
        LiteLLM["litellm:4000 (Config-Only + Redis)"]
        Infinity["infinity:7997 (INT8 ONNX ro mount)"]
    end

    subgraph Infra["Core Infrastructure"]
        PG["postgres:5432 (PG17 ops / knowledge / extensions)"]
        Redis["redis:6379 (64MiB noeviction, DB0 Lock / DB1 GW)"]
        RMQ["rabbitmq:5672 (5 Queues: Quorum + Fixed Retry + DLQ)"]
    end

    ExtLLM["External LLM Providers (Gemini / Fallback)"]
    ExtHoliday["Nager.Date Holiday API"]
    ExtWebhook["Team Webhook (Allowlist)"]
    Langfuse["Langfuse Cloud (OTel)"]

    Client -->|"HTTP / SSE + X-User-Id"| API
    API -->|"ops CRUD / Saver / Store / Outbox"| PG
    API -->|"Lua CAS Lock + Heartbeat"| Redis
    API -->|"ChatOpenAI ops-fast / ops-main"| LiteLLM
    API -->|"POST /v1/search + GET /v1/sync-status (Bearer)"| Retrieval
    API -->|"Streamable HTTP /mcp (Bearer)"| MCP
    API -.->|"Single OTel CallbackHandler"| Langfuse

    Relay -->|"Short Tx Claim ops.domain_outbox"| PG
    Relay -->|"Publisher Confirm (upsert / delete)"| RMQ

    RMQ -->|"rag.index.upsert + rag.index.delete"| Worker
    Worker -->|"POST /v1/embeddings (batch 16)"| LiteLLM
    Worker -->|"source_sync_state FOR UPDATE + Atomic Swap"| PG

    Retrieval -->|"POST /v1/embeddings + /v1/rerank"| LiteLLM
    Retrieval -->|"3-Channel Hybrid SQL + source_sync_state"| PG

    LiteLLM -->|"Cooldowns / Rate Limit (DB1)"| Redis
    LiteLLM -->|"Pre-Stream Fallback"| ExtLLM
    LiteLLM -->|"Embeddings + Rerank (num_retries=0)"| Infinity

    MCP -->|"SELECT active VIEWs only"| PG
    MCP -->|"Timeout 3s + Local JSON"| ExtHoliday
    MCP -->|"X-Idempotency-Key"| ExtWebhook
```

#### 매트릭스 1: 10컨테이너 토폴로지 · 인증 · 자원 예산 · 헬스체크

로컬 Apple Silicon M1(16GiB RAM) 기준 10컨테이너 합계 메모리 예산은 `< 6.5GiB`(`Infinity` 단독 `< 4.0GiB`, 나머지 9컨테이너 실측 합계 `< 2.8GiB` — `litellm` 실측 `~581MiB` / `mem_limit: 1g`, `rag-worker` 실측 `~569MiB`·`retrieval-service` 실측 `~594MiB` / 각 `mem_limit: 768m` 포함)로 설정합니다. 로컬에서 호스트 측 CLI·통합 테스트 실행이 필요한 내부 서비스 포트는 `127.0.0.1` 루프백에만 바인딩하고, 운영 K8s에서는 클러스터 내부 전용으로 격리합니다.

| 컨테이너 | 포트 / 노출 (로컬 / 운영) | 인증 · DB Role 경계 | 로컬 RAM 예산 | Liveness / Readiness 프로브 | 핵심 책임 |
| :--- | :--- | :--- | :---: | :--- | :--- |
| **`postgres`** | `127.0.0.1:5432` / 내부 전용 | `ops_api_rw`, `knowledge_rw`, `mcp_readonly` | ~300MiB | `pg_isready` | PG 17 + `extensions`(`vector`, `pg_bigm`), `ops`/`knowledge` 스키마 격리 |
| **`redis`** | `127.0.0.1:6379` / 내부 전용 | DB 분리 (`db 0` `lock:thread:{thread_id}`, `db 1` `litellm:*`) | `<= 64MiB` | `redis-cli ping` | `RedisThreadLock` Lua CAS, LiteLLM 라우터 쿨다운·RPM/TPM 상태 |
| **`rabbitmq`** | `127.0.0.1:5672`, `127.0.0.1:15672` / 내부 전용 | vhost `ops_flow` (`ops_flow` 계정) | `<= 300MiB` | `rabbitmq-diagnostics -q ping` | 5-큐 토폴로지(Quorum 메인 2, 고정 TTL Retry 2, DLQ 1), 로컬 관리 UI |
| **`litellm`** | `127.0.0.1:4000` / 내부 전용 | `LITELLM_MASTER_KEY` Bearer (`--num_workers 1`) | ~581MiB (`mem_limit: 1g`) | `/health/liveliness`, `/health/readiness` | LLM 2-Tier 폴백(`ops-fast`/`ops-main`) + `Infinity` 프록시 |
| **`infinity`** | `7997` (내부 전용) | 내부망 전용 (`litellm`만 접근) | `< 4.0GiB` | `GET /health` | 사전 양자화 INT8 ONNX `bge-m3` + `bge-reranker-v2-m3` (`:ro` 마운트) |
| **`api`** | `8000` (호스트 노출) | `X-User-Id`, `X-Admin-Key`, `ops_api_rw` | ~250MiB | `/health` (liveness), `/ready` (`ops` DB + `not draining`) | REST CRUD, SSE, LangGraph, HITL, BFF `sync-status`, `/metrics` |
| **`outbox-relay`** | 없음 (데몬) | `ops_api_rw` (`ops.domain_outbox`만 사용) | ~120MiB | Heartbeat 파일 갱신 (`<= 30s`) | 2단계 Outbox 클레임 → 브로커 Publisher Confirm → `PUBLISHED` 갱신 |
| **`rag-worker`** | 없음 (데몬) | `knowledge_rw`, `LITELLM_MASTER_KEY` | ~569MiB (`mem_limit: 768m`) | Heartbeat 파일 갱신 (`<= 30s`) | `upsert`/`delete` 큐 소비, 청킹·Kiwi, 배치 임베딩, 단조 Atomic Swap |
| **`retrieval-service`** | `127.0.0.1:8002` / 내부 전용 | `INTERNAL_API_TOKEN` Bearer, `knowledge_rw` | ~594MiB (`mem_limit: 768m`) | `GET /health`, `GET /ready` (`knowledge` DB) | 3채널 Hybrid RRF SQL, `LiteLLMReranker` 컷오프, `GET /v1/sync-status` |
| **`mcp-server`** | `127.0.0.1:8001` / 내부 전용 | `MCP_API_TOKEN` Bearer, `mcp_readonly` | ~150MiB | `GET /health` | `FastMCP` (`stateless_http`), 활성 VIEW 3종, 공휴일·allowlist Webhook |

#### 패키지 경계 및 의존성 격리 원칙

4개 앱 서비스(`api`, `outbox-relay`, `rag-worker`, `retrieval-service`)는 단일 저장소와 루트 [Dockerfile](../../Dockerfile)을 공유하되 서비스별 패키지 경계와 import 격리를 강제합니다. `mcp-server`는 `pgvector`·`langgraph` 의존성을 배제한 완전 독립 이미지(`mcp_server/Dockerfile`)로 분리해 `app/shared/`를 공유하지 않습니다.

*   **`app/shared/`**: 4개 `app/` 서비스 공통 기반(설정 베이스, JSON 구조화 로깅·`X-Trace-Id` 전파, PgBouncer 호환 DB 풀 팩토리, 정규화 콘텐츠 해시·포맷터, 이벤트 DTO·`200KiB` 검증기, 브로커 추상 `Protocol` 및 RabbitMQ 어댑터, LiteLLM ML HTTP 클라이언트).
*   **`app/ops/`**: `api` 전용 패키지(PID 1 서버 엔트리포인트, 인증, 분산 스레드 락, LLM 라우터, Langfuse 관측, Prometheus 메트릭, `retrieval-service`·`mcp-server` 클라이언트, `ops` 도메인 스키마·리포지토리, LangGraph 에이전트, REST/SSE/BFF 라우터).
*   **`app/relay/`**: `outbox-relay` 전용 패키지(2단계 클레임·발행·지수 백오프 데몬).
*   **`app/knowledge/`**: `knowledge` 도메인 공통 모듈(설정, 청커, 형태소 토크나이저)과 두 독립 런타임 서브패키지:
    *   **`app/knowledge/worker/`**: `rag-worker` 데몬 전용(이벤트 인덱서, `upsert`/`delete` 소비자 진입점).
    *   **`app/knowledge/api/`**: `retrieval-service` REST 서버 전용(3채널 Hybrid 리트리버, `source_sync_state` 동기화 상태 조회, FastAPI 앱).
*   **`mcp_server/`**: 독립 `FastMCP` 서비스 패키지(자체 경량 DB 풀·JSON 로거, 활성 VIEW 도구 3종, 외부 도구 2종).
*   **Import 격리 불변식**: `api` 기동 시 `sys.modules`에 `kiwipiepy`, `aio_pika`, `sentence_transformers`, `optimum`, `onnxruntime`, `torch` 6종이 로드되지 않아야 하며, 이를 단위 테스트로 강제합니다. 런타임 기본 의존성에서 로컬 PyTorch/ONNX와 `langchain-google-genai`를 제거하고, ONNX 준비 스크립트 전용 의존성은 `ml-prep` 선택 그룹으로 분리합니다.

---

### 2. PostgreSQL 17 스키마·Role 격리, PgBouncer 무분기 호환 및 마이그레이션 계약

#### 매트릭스 2: PG 스키마 · Role · 카탈로그 기본값 · 커넥션 풀 예산

[01-init-roles.sh](../../docker/postgres/01-init-roles.sh)는 `ops_flow`와 `ops_flow_test` 양 DB에 `ops`, `knowledge`, `extensions` 3개 스키마를 생성하고 `vector`와 `pg_bigm` 확장을 `extensions` 스키마에 설치한 뒤 `public` 스키마 권한을 회수합니다. 모든 세션 타임아웃과 `search_path`는 PgBouncer Transaction Pooling과의 충돌을 없애기 위해 스타트업 `options` 대신 PostgreSQL Role 카탈로그 기본값에 고정합니다.

| DB Role | `search_path` | `statement_timeout` / `idle_in_transaction` | 허용 객체 (교차 스키마 접근 금지) | 사용 서비스 & 풀 (`prepare_threshold=None` 필수) | 로컬 1x 풀 상한 | 로컬 2x `api` 풀 상한 |
| :--- | :--- | :---: | :--- | :--- | :---: | :---: |
| **`ops_api_rw`** | `ops` | `15s` / `30s` | `ops.*` 테이블·시퀀스·VIEW 전면 DML/SELECT (`knowledge`, `extensions` 접근 불가) | `api`: `ops_pool`(max 6) + `langgraph_pool`(max 8), `outbox-relay`: `relay_pool`(max 2) | `16` | `30` |
| **`knowledge_rw`** | `knowledge, extensions` | `15s` / `30s` | `knowledge.*` 테이블·시퀀스 전면 DML/SELECT + `extensions` `USAGE` (`ops` 접근 불가) | `rag-worker`: `worker_pool`(max 4), `retrieval-service`: `retrieval_pool`(max 6) | `10` | `10` |
| **`mcp_readonly`** | `ops` | `10s` / `30s` | `ops` 스키마 `USAGE` + `ops.v_active_board_posts`, `ops.v_active_policies`, `ops.v_employee_ops_profile` `SELECT` 전용 | `mcp-server`: `mcp_pool`(max 4) | `4` | `4` |
| **합계** | — | — | `public` 생성·사용 권한 회수 | PG `max_connections = 100` 대비 여유 확보 | **`30 / 100`** | **`44 / 100`** |

#### PgBouncer 무분기 호환 규칙 및 마이그레이션 계약

*   **PgBouncer Transaction Pooling 무분기 규칙**:
    1.  모든 커넥션 풀 생성 시 스타트업 `options` 인자를 제거하고, Role별 `ALTER ROLE <role> SET <param> = <val>;` 카탈로그 기본값에 의존합니다.
    2.  모든 풀에 `prepare_threshold=None`을 상시 적용합니다(`psycopg 3`에서 `0`은 첫 실행 즉시 prepare이고 `None`이 prepared statement 완전 비활성화; `langgraph_pool`은 `autocommit=True`, `dict_row`, `prepare_threshold=None`).
    3.  벡터 타입 등록(`register_vector_async`)은 `knowledge_rw`를 사용하는 `worker_pool`(`rag-worker`)과 `retrieval_pool`(`retrieval-service`)에만 적용합니다.
    4.  세션·트랜잭션 상태가 필요한 `SET LOCAL hnsw.iterative_scan`과 `pg_advisory_xact_lock`은 명시적 트랜잭션 블록 내부에서만 실행합니다.
*   **PgBouncer 우회 직접 마이그레이션 계약 ([runner.py](../../migrations/runner.py))**:
    *   PgBouncer를 거치지 않는 직접 연결(`MIGRATION_DB_DSN`) 전용으로 실행하며, 로컬 Compose에서는 원샷 `migration` 서비스로 부트스트랩합니다.
    *   실행 순서:
        1.  `statement_timeout = 0` 설정, `search_path`에 `ops, knowledge, extensions` 지정, 마이그레이션 직렬화용 `pg_advisory_lock` 획득.
        2.  `ops.schema_migrations` 확인 후 미적용 SQL을 버전 순서대로 적용(`ops.*`, `knowledge.*`, 활성 VIEW 3종).
        3.  별도 `autocommit=True`, `row_factory=dict_row`, `prepare_threshold=None` 커넥션(`statement_timeout = 0`, `search_path = ops`)에서 LangGraph `AsyncPostgresSaver.setup()`과 `AsyncPostgresStore.setup()`을 매 실행마다 멱등 호출(`CREATE INDEX CONCURRENTLY` 호환).
        4.  생성된 LangGraph 테이블·시퀀스를 포함해 `ops_api_rw`, `knowledge_rw`, `mcp_readonly`(원본 테이블 `REVOKE ALL` 후 활성 VIEW 3종만 `GRANT SELECT`) 권한을 사후 재적용하고 락을 해제합니다.

---

### 3. 도메인 이벤트 · Outbox Relay · RabbitMQ 토폴로지 · 단조 버전 정합성

#### 불변 논리 식별자 `source_key`와 `(source_version, op_rank)` 단조 순서

v3.0에서 `policy_docs`는 개정마다 새 물리 PK(`id`)를 발급하고 삭제 시 `version`을 증가시키지 않았습니다. v4.0은 모든 도메인 이벤트와 `knowledge` 테이블에 불변 논리 키 `source_key`를 도입해 물리 PK와 논리 문서 식별을 분리합니다.

*   `BOARD_POST`: `source_key = board_posts.id::text`, `source_record_id = board_posts.id`, `source_version = board_posts.version`
*   `POLICY_DOC`: `source_key = policy_docs.doc_code`, `source_record_id = policy_docs.id`, `source_version = policy_docs.version` (삭제 후 동일 `doc_code`를 재제정할 때는 `COALESCE(MAX(version), 0) + 1`로 채번해 기존 삭제 버전을 초과하도록 보장합니다.)

```text
[Monotonic Ordering Tuple — Committed SYNCED Watermark Only]
  order_key(event) = (source_version, op_rank)
    where op_rank = 0 if op_type == 'UPSERT' else 1  ('DELETE')

  Rule 1 (Same-version delete):  DELETE(v=2, rank=1) > UPSERT(v=2, rank=0)  -> Deactivate chunks, upsert tombstone (last_content_hash=NULL)
  Rule 2 (Recreate policy):      UPSERT(v=3, rank=0) > DELETE(v=2, rank=1)  -> Index new chunks
  Rule 3 (Stale / duplicate):    (v, rank) <= (last_v, last_rank)           -> Log & no-op ACK (do not overwrite state)
  Rule 4 (Failure isolation):    FAILED / DEAD_LETTER NEVER advance (last_v, last_rank);
                                 first failure inserts sentinel (0, 0); update failure fields ONLY if (v, rank) > (last_v, last_rank)
```

*   **`ops.domain_outbox`**: `ops` 쓰기 트랜잭션 안에서 원본 변경과 함께 적재되는 이벤트 대기 테이블입니다(`event_id`, `source_key`, `source_version`, `op_type`, `routing_key`, `trace_id`, `payload_json`, 2단계 클레임용 `status`/`lock_token`/`locked_at`/`retry_count`/`next_retry_at`).
*   **`knowledge.source_sync_state`**: `(source_type, source_key)` 기준 문서별 **최종 `SYNCED` 워터마크**(`last_source_version`, `last_op_rank`, `last_content_hash`, `last_event_id`)와 최신 동기화 상태(`last_status`, `last_error_code`, `retry_count`, `updated_at`)를 단일 관리합니다. `(last_source_version, last_op_rank)`는 오직 `SYNCED` 커밋 시에만 전진시켜 실패 이벤트의 재시도·DLQ 재주입이 구버전으로 오인 스킵되는 자가 교착을 방지합니다. 삭제 문서의 구버전 부활을 막기 위해 정리 대상에서 제외합니다.
*   **`knowledge.rag_chunks`**: `source_key` + `source_record_id`와 3채널 Partial Index(`WHERE is_active = TRUE`: HNSW `embedding`, GIN `tsv_content`, GIN `LOWER(content)`)를 유지합니다.
*   **Fat Event 200KiB 상한 단일 검증**: 이벤트 봉투(`KnowledgeSyncEvent`) 직렬화 시점의 단일 검증기에서 UTF-8 바이트 길이가 `<= 200KiB (204,800 bytes)`인지 검사합니다. API 쓰기 요청에서 초과하면 `413 Payload Too Large`를 반환하고, 발행기 방어선에서 초과하면 즉시 `DEAD_LETTER`로 전이합니다. `DELETE` 이벤트는 `payload = null`, `content_hash = null`, `op_rank = 1`로 고정합니다.

#### 2단계 `outbox-relay` 및 RabbitMQ 5-큐 토폴로지

```mermaid
flowchart LR
    Outbox["ops.domain_outbox (PENDING)"] -->|"Short Tx Claim -> PUBLISHING"| Relay["outbox-relay"]
    Relay -->|"Confirm: ops.knowledge.upsert"| Ex["Exchange: ops.knowledge.events (topic)"]
    Relay -->|"Confirm: ops.knowledge.delete"| Ex

    Ex -->|"ops.knowledge.upsert"| QUpsert["Queue: rag.index.upsert (Quorum, limit=5, DLX->DLQ)"]
    Ex -->|"ops.knowledge.delete"| QDelete["Queue: rag.index.delete (Quorum, limit=5, DLX->DLQ)"]

    QUpsert --> WorkerUpsert["rag-worker (Upsert Consumer, Embed Batch=16)"]
    QDelete --> WorkerDelete["rag-worker (Delete Consumer, No ML)"]

    WorkerUpsert -.->|"Retry 1..4"| RUpsert["Queue: rag.index.upsert.retry (Fixed TTL 30s)"]
    WorkerDelete -.->|"Retry 1..4"| RDelete["Queue: rag.index.delete.retry (Fixed TTL 10s)"]
    RUpsert -.->|"DLX '' -> rag.index.upsert"| QUpsert
    RDelete -.->|"DLX '' -> rag.index.delete"| QDelete

    QUpsert -.->|"Delivery Limit Exceeded"| DLQ["Queue: rag.index.dlq (Quorum)"]
    QDelete -.->|"Delivery Limit Exceeded"| DLQ
    WorkerUpsert -.->|"Retry Exhausted / Non-Retryable"| DLQ
    WorkerDelete -.->|"Retry Exhausted / Non-Retryable"| DLQ
```

1.  **`outbox-relay` 2단계 클레임·복구 및 TOAST 방지**:
    *   외부 I/O를 배제한 짧은 DB 트랜잭션에서 `PENDING` 또는 60s 만료 `PUBLISHING` 행을 `FOR UPDATE SKIP LOCKED`로 클레임합니다. 만료 회수 시 `retry_count + 1 >= max_retries`이면 `DEAD_LETTER`로 전이해 포이즌 행의 무한 재클레임을 차단합니다.
    *   트랜잭션 외부에서 RabbitMQ Publisher Confirm으로 발행하고, 확인되면 짧은 트랜잭션에서 `lock_token` 일치 조건으로 `status = 'PUBLISHED'`, `published_at = NOW()`, **`payload_json = NULL`**(최대 200KiB 본문의 PostgreSQL TOAST 비대화 방지)로 갱신합니다.
    *   일시 발행 실패 시 지수 백오프(`next_retry_at`)와 함께 `PENDING`으로 복귀하고, 배치 중간 브로커 장애 시 미시작 클레임 행은 즉시 `PENDING`으로 반납합니다. 루프 지수 백오프 상한은 `15s`로 제한해 `<= 30s` Heartbeat 헬스체크와 충돌하지 않게 합니다.
2.  **RabbitMQ 5-큐 토폴로지 및 `rag.index.delete` 전용 큐**:
    *   토픽 익스체인지 `ops.knowledge.events` 아래 **5개 큐**로 단순화합니다: 메인 Quorum Queue 2종(`rag.index.upsert`, `rag.index.delete`), 큐별 단일 고정 TTL 재시도 Quorum Queue 2종(`rag.index.upsert.retry` 30s, `rag.index.delete.retry` 10s — default exchange `""` DLX로 각자 메인 큐에 복귀), 최종 격리 Quorum Queue 1종(`rag.index.dlq`).
    *   4개 DLX 보유 Quorum Queue(`rag.index.upsert`, `rag.index.delete`, `.retry` 2종) 모두 **`x-dead-letter-strategy: "at-least-once"`와 필수 동반 인자 `x-overflow: "reject-publish"`**를 선언하고 `rag.index.dlq`를 먼저 선언해, RabbitMQ 3.13 `406 PRECONDITION_FAILED`와 무음 메시지 유실을 모두 차단합니다(메인 큐 2종은 `x-delivery-limit: 5`, DLX `""` → `rag.index.dlq`).
    *   앱 레벨에서 Retry 큐나 DLQ로 이관할 때는 반드시 **대상 큐 Publisher Confirm 완료 후 원본 메시지 ACK** 순서를 지킵니다.
    *   삭제 이벤트(라우팅 키 `ops.knowledge.delete`)는 전용 큐 `rag.index.delete`와 별도 AMQP 채널·독립 소비자로 우회해 대량 `UPSERT` 백로그나 `Infinity` 장애 중에도 ML 추론 없이 5s 이내에 검색에서 제외됩니다(최종 일관성, API 측 동기 재검증 없음).
3.  **`rag-worker` 소비자 커넥션·채널 격리, Pre-Embedding 스킵, 마이크로 배치 및 Atomic Swap**:
    *   `rag-worker`는 `rag.index.upsert`(`prefetch_count=1`)와 `rag.index.delete`(`prefetch_count=8`)에 **독립 `RabbitMQEventConsumer` 인스턴스 2개(독립 AMQP 커넥션·채널)**를 할당하고 Quorum 큐 선언 경합을 피하기 위해 순차 기동함으로써 TCP 백프레셔까지 완전 격리합니다. `chunk_document`/`tokenize_for_index` CPU 연산은 전용 `ThreadPoolExecutor(max_workers=1)`로 오프로드해 대용량 문서 처리 중에도 `rag.index.delete` 소비와 AMQP heartbeat가 블로킹되지 않게 합니다.
    *   `UPSERT` 소비자는 청킹·임베딩 직전에 `knowledge.source_sync_state`를 경량 선조회해 이미 적용 완료된 구버전·중복(`(event.source_version, event.op_rank) <= (last_source_version, last_op_rank)`)만 `Infinity` 호출 없이 즉시 단락 처리합니다(`content_hash` 단독 단락 금지 — 삭제 후 동일 본문 재제정 및 규정 메타데이터 개정 유실 방지).
    *   임베딩은 `EMBED_MAX_CONCURRENCY=1`과 `EMBED_BATCH_SIZE=16` 마이크로 배치 분할로 실행하고 배치 경계마다 종료 이벤트를 확인해 대용량 문서 점유와 `SIGTERM` `SIGKILL`을 완화합니다.
    *   최종 짧은 쓰기 트랜잭션에서 논리 문서 단위 `pg_advisory_xact_lock` + `knowledge.source_sync_state FOR UPDATE`로 직렬화한 뒤 `(source_version, op_rank)` 단조 비교를 재확인합니다.
    *   최신 이벤트라면 `UPSERT`는 구버전 청크 `is_active = FALSE` + 신규 청크 `ON CONFLICT DO UPDATE` Atomic Swap(`knowledge.rag_chunks.content_hash`에는 청크별 `TextChunk.content_hash` 저장)을 수행하고 `source_sync_state`(`last_status = 'SYNCED'`, `last_content_hash = doc_hash`)로 워터마크를 전진시키며, `DELETE`는 모든 활성 청크 `is_active = FALSE` 처리와 함께 `knowledge.source_sync_state`(`last_op_rank = 1`, **`last_content_hash = NULL`**, 미존재 시 tombstone `INSERT`, `last_status = 'SYNCED'`)를 갱신합니다. 중복·구버전 이벤트는 기존 상태를 덮어쓰지 않고 구조화 로그 기록 후 no-op `ACK`하며, 실패 시에는 `(v, rank) > (last_v, last_rank)` 가드 하에 워터마크를 올리지 않고 `last_status`·`last_error_code`·`retry_count`만 기록합니다.

#### BFF 동기화 상태 조회 및 데이터 보존 정책

*   **단일화된 BFF `GET /api/v1/rag/sync-status`**: `retrieval-service`의 내부 `GET /v1/sync-status`(`INTERNAL_API_TOKEN` Bearer)는 `knowledge.source_sync_state`의 상태별 집계(`synced`, `failed`, `dead_letter`)와 최근 갱신 목록(`last_error_code`만 포함, raw 예외 스택 비노출)만 조회합니다. `api`는 자기 스키마의 `ops.domain_outbox` 집계(`outbox_pending`, `outbox_publishing`, `outbox_dead_letter`)와 이를 병합 반환합니다(`retrieval-service` 장애 시 `knowledge_status: "unavailable"` 부분 응답). 브로커 큐·DLQ 깊이는 로컬 RabbitMQ UI(`15672`) 및 운영 브로커 모니터링에서 직접 관측합니다.
*   **데이터 보존 정책**: 별도 정리 CLI를 두지 않고 운영 배치 SQL로 주기 정리합니다(`ops.domain_outbox` `PUBLISHED` 7일 경과분, `knowledge.rag_chunks` `is_active = FALSE` 및 `created_at` 30일 경과분 삭제; `knowledge.source_sync_state`는 영구 보존).

---

### 4. LiteLLM Proxy + 자체 호스팅 `Infinity` + Langfuse v5 OTel 및 SDK 경계 방어

#### LiteLLM Proxy 라우팅 및 다단계 타임아웃 예산

*   `api`는 벤더별 SDK 대신 `ChatOpenAI`만 사용하며, `LITELLM_LLM_BASE_URL`과 논리 별칭 `ops-fast`, `ops-main`만 지정합니다. `rag-worker`와 `retrieval-service`는 `LITELLM_ML_BASE_URL`과 `ops-embed`, `ops-rerank`만 호출합니다.
*   **폴백 분리 원칙 (Gemini 단독 체인 고정, `OPENAI_API_KEY` 미사용)**:
    *   `ops-fast`(무상태 라우팅·단순 응답·요약·프로필 추출): 주 `gemini/gemini-3.5-flash-lite`(`gemini-2.5-flash-lite`가 신규 API 키 404 폐기됨에 따라 Google 404 안내 공식 후속 모델 적용) + 폴백 `ops-fast-fallback`(`gemini/gemini-3.1-flash-lite`), 양쪽 모두 `reasoning_effort: disable`(`thinkingLevel: minimal`, `includeThoughts: false`)로 Pre-Stream `429/503/504` 자동 폴백을 처리합니다(`api`는 벤더 중립 `ChatOpenAI` + 별칭만 호출하므로 추후 타 벤더 추가 시 YAML 변경만으로 전환 가능).
    *   `ops-main`(멀티턴 ReAct·HITL): 주 `gemini/gemini-3.5-flash-lite` + **동일 벤더 패밀리 내 대체 모델** `ops-main-fallback`(`gemini/gemini-3.1-flash-lite`, 양쪽 모두 `reasoning_effort: low`)으로 1차 폴백을 고정해, 턴 중 전환 시에도 Gemini `__thought__` 서명 포함 `tool_call['id']`가 호환되도록 보장합니다.
    *   `ops-embed` / `ops-rerank`: 타 모델·클라우드 폴백 금지, **`router_settings.model_group_retry_policy` + 요청 kwargs 양단에서 재시도 `0` 고정**으로 `Infinity` 장애 시 타임아웃 누적과 SSE 슬롯 점유를 차단합니다. 단일 배포 ML 별칭이 일시 실패 2회 후 30s 쿨다운 블랙아웃에 빠지지 않도록 운영 `litellm-ml`은 `disable_cooldowns: true`를 적용하고, 로컬 단일 `litellm`에서는 `allowed_fails_policy`로 타임아웃 쿨다운을 완화합니다.
*   **전역 설정**: `cache: false`(Redis `64MiB` OOM 차단), Langfuse 콜백 비활성화(이중 Span 차단), `general_settings.return_raw_model_name: true` 설정 유지(LiteLLM `v1.113.5`에서는 `complexity_router` 전용 플래그로 동작하며 일반 primary hit 응답 본문 `model`에는 그룹 별칭이 남고 실제 모델명은 **`x-litellm-model-name` 응답 헤더**로 반환됨)에 따라 `api`는 `x-litellm-model-name` 헤더를 1순위 귀속 소스로 사용합니다. Redis `db 1` 라우터 쿨다운·별칭별 RPM/TPM 상한을 적용하며, 헬스 프로브는 `/health/liveliness`와 `/health/readiness`만 사용합니다(`/health` 금지). 운영 K8s에서는 동일 이미지를 `litellm-llm`과 `litellm-ml` 두 Deployment와 별도 API 키로 분리합니다.

| 호출 구간 | Connect | Read / Total | 재시도 정책 | 설계 근거 (부등식) |
| :--- | :---: | :---: | :--- | :--- |
| `litellm` → 외부 LLM (1회 시도) | — *(단일 `timeout` 적용)* | `20s` (전체 `litellm_params.timeout`) | `TimeoutErrorRetries: 0`, `429/503` 재시도 후 Fallback | 1차 타임아웃(`20s`) + 폴백 최대(`20s`) = `40s < api` Read(`45s`) |
| `api` (`ChatOpenAI`) → `litellm` | `3s` | `45s` | `max_retries: 0` | `45s < 55s` SSE 드레인 창; 이중 재시도 차단 |
| `retrieval-service` → `litellm` (`ops-embed`) | `2s` | `4s` | `0` (`model_group_retry_policy` + kwargs) | 단일 쿼리 임베딩 지연 상한 |
| `retrieval-service` → `litellm` (`ops-rerank`) | `2s` | `8s` | `0` (`model_group_retry_policy` + kwargs) | `p95 < 2.0s` + 순간 스파이크 여유 |
| `api` (`RetrievalClient`) → `retrieval-service` | `2s` | `16s` | 없음 (Fail-Closed) | `ops-embed(4s) + SQL(~2s) + ops-rerank(8s) < 16s` |
| `rag-worker` → `litellm` (`ops-embed` 배치 16) | `2s` | `30s` | `0` (브로커 Retry 큐 위임) | `30s` 내 마이크로 배치 완료 보장 |
| `api` (`McpClient`) → `mcp-server` | `2s` | `10s` | 없음 (오류 `ToolMessage`) | 공휴일 3s / Webhook 5s 하위 타임아웃 포괄 |

#### `Infinity` 사전 양자화 서빙 및 Fail-Closed 장애 격리

*   **호스트 바인드 마운트 기반 사전 양자화**: 일회성 준비 CLI([prepare_infinity_onnx.py](../../scripts/prepare_infinity_onnx.py))가 저메모리 FP32 스테이징 → `Gemm` 분해 → `Gather` 제외 INT8 양자화 → `BAAI/bge-m3` 출력 노드명 `token_embeddings` → `last_hidden_state` 패치 파이프라인을 실행해 gitignore 호스트 디렉터리(`./.cache/infinity_onnx`)에 표준 `model.onnx` 레이아웃으로 저장합니다.
*   **서빙 계약**: `infinity` 컨테이너는 `./.cache/infinity_onnx:/models:ro` 읽기 전용 마운트, `--engine optimum`, `--served-model-name BAAI/bge-m3` / `BAAI/bge-reranker-v2-m3`, `--url-prefix ""`, `HF_HUB_OFFLINE=1`, 쓰기 가능한 별도 `HF_HOME`/`TMPDIR`(`/tmp`)로 기동해 `EROFS`와 모델명 불일치를 차단하며 `< 4.0GiB` RAM·`< 60s` 기동 예산(Open Question 1 실측 통과)을 충족합니다.
*   **`LiteLLMReranker` 및 Fail-Closed 계약**: Cohere 규격 응답은 관련도 내림차순으로 반환되므로 `index` 필드로 원문 순서의 점수 배열을 복원하고 모든 점수가 `[0.0, 1.0]` 유한 범위인지 검증합니다. `retrieval-service`가 타임아웃·연결 오류·5xx로 실패하면 `search_workspace_knowledge` 도구는 `NO_RELEVANT_DOCUMENTS`와 구분되는 `RAG_SERVICE_UNAVAILABLE` 시그널을 반환하고, 에이전트는 추가 검색 재시도 없이 일시 장애를 안내합니다.

#### `ChatOpenAI` · LiteLLM · Langfuse v5 경계 방어

1.  **`approval_id` 및 `X-Idempotency-Key` SHA-256 정규화**: `turn_messages` 내부 원본 `tool_call['id']`는 유지하되, 외부 식별자(`approval_id`, `X-Idempotency-Key`)는 `f"{thread_id}:{hashlib.sha256(tool_call['id'].encode('utf-8')).hexdigest()[:16]}"`로 결정적 생성합니다.
2.  **Langfuse v5 스트리밍·비스트리밍 실제 모델명 귀속 (`x-litellm-model-name` 헤더 우선)**: `langfuse>=5.3.0`의 `CallbackHandler.on_llm_end`는 `super().on_llm_end()` 내부에서 OTel Generation 스팬을 종료하며, `langchain-core>=1.9.5` 스트리밍 종료 시 `response.llm_output`은 `None`으로 전달되고 `BaseChatModel.agenerate()`는 내부 `_agenerate_with_cache()`를 자식 `asyncio.create_task()`(복사된 `ContextVar` 컨텍스트)로 실행합니다. 또한 LiteLLM `v1.113.5`는 primary hit 시 JSON 본문 `model` 필드에 그룹 별칭(`ops-fast`/`ops-main`)을 남기고 실제 프로바이더 모델명을 **`x-litellm-model-name` 응답 헤더**에 기록합니다. 따라서 `LiteLLMChatOpenAI(ChatOpenAI)`는 `_agenerate`/`_astream` 호출별로 관리되는 가변 슬롯 `ContextVar`를 스코핑해 공유 `httpx` 응답 훅이 캡처한 모델명 헤더(우선순위: `x-litellm-model-name` > `x-litellm-model` > `x-litellm-response-model` > `x-litellm-call-model`, `x-litellm-model-id` 해시 사용 금지)를 해당 호출의 `AIMessage`/`AIMessageChunk` `response_metadata["litellm_model_name"]`에 직접 각인합니다. 서브클래스 `LiteLLMAwareCallbackHandler`는 `super().on_llm_end()` **호출 직전** `response.llm_output`이 `None`이면 빈 딕셔너리로 초기화한 뒤, (1순위) 미소비 `ContextVar` 헤더 → (2순위) `response_metadata["litellm_model_name"]`(실제 `x-litellm-model-name` 헤더 각인값 — `ainvoke`/`astream`/`with_structured_output`/LangGraph 노드 및 병렬·순차 호출 전 경로에서 누수 없이 유지) → (3순위 폴백) 본문 `response_metadata["model_name"]` → `llm_output["model_name"]` 순으로 추출·벤더 접두사 정규화해 `response.llm_output["model_name"]`에 선주입합니다.
3.  **이중 재시도 차단, 조기 EOF 감지 및 `X-Trace-Id` 전파**: `LiteLLMChatOpenAI`(`ChatOpenAI` 서브클래스)는 `max_retries=0`, `stream_usage=True`, `require_finish_signal=True`로 고정합니다. 공유 비동기 HTTP 클라이언트의 요청 훅으로 `trace_id`를 `X-Trace-Id` 헤더에 자동 주입하고 매 호출 직전 헤더 상태를 초기화하며, 응답 훅에서 `x-litellm-model-name`을 캡처하고 앱 종료 시 클라이언트를 정상 해제합니다.
4.  **Thinking/Reasoning 블록 차단**: 스트리밍 필터 차단 목록에 `reasoning_content`와 `redacted_thinking`을 추가하며, 벤더별 추론 제어 파라미터(`reasoning_effort: disable`/`low` 등)는 앱 코드가 아닌 `litellm_config.yaml` 별칭별로만 관리합니다.

---

### 5. 분산 `RedisThreadLock`, Redis 격리 및 장기 기억 저장소 경계

```mermaid
sequenceDiagram
    participant C1 as Client A (Pod 1)
    participant P1 as api Pod 1
    participant R as Redis (DB0 / redis-lock)
    participant P2 as api Pod 2
    participant C2 as Client B (Pod 2)

    C1->>P1: POST /api/v1/chat/stream (thread_id=T1)
    P1->>R: Lua Acquire (NX PX 30000 -> owner_token A)
    R-->>P1: OK (LockLease A)
    par Concurrent Conflict
        C2->>P2: POST /api/v1/chat/resume (thread_id=T1)
        P2->>R: Lua Acquire (NX PX 30000 -> owner_token B)
        R-->>P2: nil
        P2-->>C2: 409 Conflict (code=thread_locked)
    and Heartbeat Loop (every 10s, socket_timeout=2s)
        P1->>R: Lua Renew (owner_token == A -> PEXPIRE 30000)
        R-->>P1: 1 (OK)
    end
    Note over P1,R: Renew == 0 OR 2 consecutive failures OR now >= deadline - 5s -> Cancel graph.astream + event: error (lock_lost)
    P1->>R: ASGI Wrapper finally + asyncio.shield Lua Release
    P1-->>C1: SSE done
```

#### `RedisThreadLock` Lua CAS, 자가 펜싱 및 단일 해제 소유자

*   **비동기 `ThreadLock` Protocol & Lua CAS**: `LockLease(thread_id, owner_token, ttl_ms=30_000)`를 도입하고, Acquire·Renew(10s 주기)·Release를 Lua 스크립트로 원자화해 TTL 만료 후 타 파드가 잡은 락을 오삭제하는 버그를 차단합니다. Redis 장애 시에는 락 경합(`409`)과 구분되는 전용 예외(`ThreadLockUnavailableError`)를 발생시켜 채팅 쓰기 경로만 `503 (code="lock_backend_unavailable", Retry-After: 5)`로 Fail-Closed 처리합니다.
*   **단조 시계 기반 자가 펜싱**: Redis 클라이언트에 `socket_connect_timeout=2.0`, `socket_timeout=2.0`을 강제하고, `event_generator()`는 `graph.astream()`을 별도 **자식 `asyncio.Task`**로 격리해 소비합니다. 하트비트 태스크가 CAS `0`(소유권 상실), 연속 2회 갱신 실패, 또는 단조 시계 `now >= lease_deadline - 5.0` 중 하나에 도달하면 자식 스트림 태스크만 즉시 취소·정리한 뒤 `event_generator()`가 안전하게 `event: error (code="lock_lost", retryable=true, partial=has_emitted_tokens)`를 전송합니다.
*   **단일 해제 소유자 고정**: 기존 v3.0 `app/api/v1/chat.py`의 이중 해제(`_LockReleasingStreamingResponse` + `event_generator` `finally`)를 제거하고, 스트림 시작 전 클라이언트 단절에도 좀비 락이 남지 않도록 **ASGI 응답 래퍼([chat.py](../../app/ops/api/v1/chat.py) `_LockReleasingStreamingResponse.__call__`의 `finally` + `asyncio.shield` + 멱등 `released` 플래그)**를 유일한 해제 소유자로 고정합니다.

#### Redis 2종 격리 정책 및 장기 기억 동시성 경계

*   **Redis 용도 2종 고정**: 로컬 Compose는 `--appendonly no --save "" --maxmemory 64mb --maxmemory-policy noeviction` + `litellm_settings.cache: false` + DB 분리(`db 0` 스레드 락 전용, `db 1` LiteLLM 쿨다운 전용)를 적용합니다. 운영 K8s는 `redis-lock`(`noeviction`)과 `redis-gateway`(`volatile-lru`)를 물리 분리해 게이트웨이 트래픽 급증이 스레드 락 OOM으로 전이되지 않게 합니다.
*   **백그라운드 프로필 추출 동시성 경계**: v3.0 설계의 프로세스 로컬 `asyncio.Lock` 방식과 별도 `pg_advisory_xact_lock` 방식은 모두 폐기합니다. 5개 화이트리스트 슬롯 KV의 `AsyncPostgresStore.aput`(`index=False`)은 PostgreSQL 행 단위 `ON CONFLICT DO UPDATE`로 이미 다중 레플리카 원자적(last-writer-wins)이므로, LLM 슬롯 추출을 DB 커넥션 외부에서 비동기 수행한 뒤 네이티브 `aput`에 위임합니다(별도 락·크로스 풀 중첩·툼스톤 스키마 제거; 백그라운드 추출과 `DELETE /api/v1/memory/{user_id}` 간 초단기 경합은 `Risks & Mitigations`의 알려진 한계로 기록합니다).

---

### 6. Stateless HPA, `GET /metrics`, 90s Graceful Shutdown 및 오류·UX 계약

#### HPA 지표 정합성 및 경량 `GET /metrics`

*   **`DB pool utilization` 트리거 미채택**: DB 병목 상황에서 파드를 늘리면 커넥션 경합을 증폭시키므로 HPA 지표에서 제외합니다. 풀 대기 타임아웃 시 `api`는 즉시 `503 Service Unavailable`(`Retry-After: 5`, `code="db_pool_exhausted"`)로 백프레셔를 반환합니다.
*   **`/ready`에서 `Redis` 분리**: `api` `/ready`는 파드 고유 트래픽 수용 상태(`ops` DB 연결 + `not is_draining`)만 검사합니다. Redis 일시 장애로 모든 파드가 K8s Service에서 일괄 퇴출되어 게시판·규정 CRUD와 이력 조회까지 마비되는 운명 공유를 차단하고, Redis Fail-Closed는 채팅 쓰기 진입점(`/chat/stream`, `/chat/resume`)으로 국소화합니다.
*   **표준 `prometheus-client` 기반 `GET /metrics`**: 커스텀 직렬화 대신 `prometheus-client`로 최소 운영 지표(`api_active_sse_connections` Gauge 및 요청/장애 Counter)를 노출합니다. 운영 K8s HPA는 CPU/Memory, 파드당 활성 SSE 연결 수 상한, `maxReplicas`, `scaleDown.stabilizationWindowSeconds`를 조합합니다.

#### PID 1 및 90s Graceful Shutdown 계약

*   [Dockerfile](../../Dockerfile)은 `uv run` 래퍼를 제거하고 Python 프로세스를 직접 PID 1로 실행해 `SIGTERM` 전달을 보장합니다.
*   `handle_exit` 오버라이드는 `is_draining = True` 설정 후 동기 POSIX 시그널 안전성을 위해 `loop.call_soon_threadsafe(drain_event.set)`으로 이벤트 루프에 통지합니다. `uvicorn==0.57.0`의 기본 `timeout_lame_duck=0`은 리스닝 소켓을 즉시 폐쇄해 `/ready 503` 프로브가 `ConnectionRefusedError`로 실패하므로, **`timeout_lame_duck=5`**(신규 `/ready 503` 및 `503 code="server_draining"` 공지 창) + **`timeout_graceful_shutdown=60`** + 앱 `55s` `sse_cancel_event`(자식 스트림 태스크 취소 후 `event: error code="server_shutdown"` 송신 및 락 해제) + FastAPI `lifespan`(`BG Profile 10s` → `langfuse.flush()` → `HTTP/DB/Redis 풀 종료 5s`) 순서로 비중첩 예산(`preStop 5s + lame_duck 5s + SSE 55s + BG 10s + Flush/Pools 5s = 80s < 90s`)을 유지합니다.
*   데몬 워커도 종료 유예를 명시합니다: `outbox-relay`는 `stop_grace_period: 15s`(진행 중 1건 완료 후 미시작 클레임 행 `PENDING` 반납), `rag-worker`는 `stop_grace_period: 30s`(소비자 즉시 취소 후 다중 마이크로 배치 경계에서 종료 이벤트 확인·미완료 시 `nack(requeue=True)`).

```text
0s       5s       10s                                   65s        75s     80s      90s
|--------|--------|-------------------------------------|----------|-------|--------|
 preStop  lame_duck SSE Active Stream Drain (55s max)    BG Profile  Flush/  Safety   SIGKILL
  (5s)     (5s:     (at 55s cancel child stream task,    Drain       Pools   Margin
          /ready503  emit server_shutdown & unlock)      (10s)       (5s)    (10s)
          socket
          open)
```

#### LangGraph 상태 머신 · 오류 계약 및 콘솔 복구 UX

*   **LangGraph 상태 머신 및 관측성 계승**: v3.0의 전체 그래프 토폴로지, `max_iterations=3`, `recursion_limit=25`, `turn_messages` 분리, `HumanMessage` 경계 `RemoveMessage`, 동기 `ops.chat_audit_logs` 기록([architecture.md](../architecture.md#44-langgraph-상태-머신-장기-기억-및-state-압축))을 그대로 계승합니다. 모든 Python 서비스는 공통 JSON 구조화 로거와 `X-Trace-Id` / `x-trace-id` 헤더 전파를 적용합니다.
*   **표준 오류 계약 및 콘솔 복구 UX**:
    *   모든 HTTP 오류 바디를 전역 예외 핸들러로 `{"code": str, "detail": str}`로 통일합니다(`400`, `401`, `403`, `404`, `405`, `409` `thread_locked`/HITL 불일치/`version_conflict`/`conflict`, `413` `payload_too_large`, `422` `validation_error`, `503` `db_pool_exhausted`/`server_draining`/`lock_backend_unavailable`/`service_unavailable`, 일반 `http_error`).
    *   SSE `event: error` 페이로드는 `{"code": str, "message": str, "retryable": bool, "partial": bool}`(JSON `true`/`false`)로 확장합니다.
    *   [index.html](../../app/static/index.html)은 `409`/`503` 또는 `retryable: true` 스트림 오류 시 입력창 메시지를 복원하고, HITL 승인/거절이 `!response.ok` HTTP 오류·네트워크 오류·SSE `event: error`로 실패하면 승인 버튼을 재활성화합니다.

---

### 7. 로컬-운영 패리티 매트릭스

#### 매트릭스 3: 로컬 10컨테이너 Compose vs 운영 Kubernetes 패리티

| 구성 요소 | 로컬 Docker Compose (`M1 16GiB < 6.5GiB`) | 운영 Kubernetes (HPA Multi-Replica) | 코드 분기 여부 |
| :--- | :--- | :--- | :---: |
| **`api`** | 1개(동시성 테스트 시 `api-2` 프로필 추가), `stop_grace_period: 90s` | HPA 다중 레플리카(CPU/Mem + `/metrics` SSE 수 + `maxReplicas`), `terminationGracePeriodSeconds: 90`, `preStop: sleep 5` | **없음 (무분기)** |
| **Ingress / LB** | 미포함 (`localhost:8000` 직접 호출) | Ingress / L7 LB (`proxy_buffering off`, SSE 타임아웃 `>= 90s`, `/metrics` 외부 차단, HTTP RPM 제한) | **없음** |
| **PostgreSQL + 풀링** | 단일 `postgres:5432` 직접 연결 (총 풀 `<= 30`, 2x `<= 44`) | Managed PG 17 + Role별 PgBouncer Transaction Pooling ([runner.py](../../migrations/runner.py)만 직접 DSN 우회) | **없음 (`prepare_threshold=None`, `options` 없음)** |
| **Redis** | 단일 `redis:6379` (`64MiB`, `noeviction`, `db 0`/`db 1` 분리) | 물리 분리: `redis-lock`(`noeviction`) + `redis-gateway`(`volatile-lru`) | **환경변수 DSN 분리만 사용** |
| **이벤트 브로커** | `rabbitmq:5672` (5-큐 토폴로지 + UI `15672`) | `AWS SNS` + `AWS SQS` (`EventPublisher`/`EventConsumer` `Protocol` 구현체 교체) | **브로커 어댑터 교체 (후속 확장)** |
| **LiteLLM Proxy** | 단일 `litellm:4000` (Config-Only + Redis `db 1`, 단일 마스터 키) | 무상태 분리: `litellm-llm` + `litellm-ml` Deployment (`LITELLM_LLM_KEY` / `LITELLM_ML_KEY` 키 분리) | **환경변수 URL·키 분리만 사용** |
| **`Infinity` ML** | 단일 `infinity:7997` (`bge-m3` + `bge-reranker-v2-m3`, `:ro` 마운트) | 역할 분리: `infinity-embed` + `infinity-rerank` (CPU 또는 GPU 노드풀 독립 확장) | **LiteLLM `api_base` 설정만 변경** |
| **`outbox-relay` / `rag-worker` / `retrieval-service` / `mcp-server`** | 각 1컨테이너 (`stateless_http=True`, `INTERNAL_API_TOKEN`) | 각 독립 Deployment (다중 레플리카 수평 확장 가능) | **없음 (무분기)** |

## Open Questions (Closed — 실측 게이트 통과 완료)

구현 전환 전 실측 게이트로 검증해 닫은 기술 불확실성 두 건의 최종 결과를 기록합니다.

*   **Question 1 (사전 양자화 캐시 실측 게이트 — M1 ARM64 `Infinity` 자원·지연·점수 스케일, Phase 2-A & Phase 5 실측 통과)**: 호스트 준비 스크립트([prepare_infinity_onnx.py](../../scripts/prepare_infinity_onnx.py))가 생성한 `BAAI/bge-m3`(`token_embeddings` → `last_hidden_state` 패치 포함)와 `BAAI/bge-reranker-v2-m3` INT8 ONNX 캐시가 Apple Silicon M1 ARM64 Docker의 `Infinity` 컨테이너에서 최종 실측 기준 단독 피크 `2.2890 GiB < 4.0GiB` RAM, 워밍 기동 `8.132s < 60s`, `RERANK_TOP_K=12` p95 `1.5350s < 2.0s`, `[0.0, 0.9856]` Sigmoid 분포 및 `SCENARIO2_QUERY` Top-2(`post:seed_dec_dinner:v1#c0`, `policy:POL-EXPENSE:v1#c3`)를 모두 통과함에 따라 레거시 `app/rag/ml_models.py`를 안전하게 삭제했습니다(10컨테이너 합계 `4.5117 GiB < 6.5GiB`, 양쪽 Kiwi `cong` 동시 적재 기준).
*   **Question 2 (LiteLLM-Gemini 경계 스모크 게이트 — `ChatOpenAI → LiteLLM → Gemini` 호환성, Phase 1~5 실측 통과)**: [pyproject.toml](../../pyproject.toml)에 고정된 패키지 버전 조합에서 `ChatOpenAI`가 LiteLLM Proxy를 경유해 Gemini(`ops-fast`/`ops-main`)를 호출할 때 (a) `with_structured_output(RouteDecision)` 엄격 파싱, (b) 합성 2턴 ReAct 도구 호출 및 동일 벤더 패밀리 폴백(`ops-main` → `ops-main-fallback`) 시 `__thought__` `thought_signature` 유지, (c) Gemini 3+ 모델에 대한 `reasoning_effort`(`disable`/`low`) 매핑 무오류 수락 및 LiteLLM `v1.113.5`의 `x-litellm-model-name` 응답 헤더 우선 귀속·`LiteLLMAwareCallbackHandler`를 통한 Langfuse v5 실제 모델명 귀속을 [smoke_litellm.py](../../scripts/smoke_litellm.py)로 검증 완료했습니다.

## Alternatives Considered

설계 과정에서 검토 후 기각한 13개 대안과 채택안 대비 트레이드오프를 기록합니다.

### Alternative 1: v3.0 로컬 ONNX ML(`app/rag/ml_models.py`, 삭제 완료) 유지 및 3컨테이너/8GiB 고정

*   **Pros**: 네트워크 홉과 컨테이너 수가 최소(3개)로 유지되고, `api`와 ML 추론 간 직렬화 지연이 없습니다.
*   **Cons**: `api` 레플리카 1개당 3~4GiB RAM을 점유하고 `uvicorn --workers 1`에 묶여 Kubernetes HPA 수평 확장이 불가능합니다. 또한 임베딩·리랭킹 호출이 LiteLLM Proxy를 경유하지 못합니다.
*   **Reason for Rejection**: `api` 수평 확장성과 모든 AI 호출의 LiteLLM Proxy 단일 경유라는 v4.0 핵심 요구사항에 위배됩니다.

### Alternative 2: 클라우드 Embedding/Rerank API 및 타 벤더 자동 폴백

*   **Pros**: 로컬 Docker에서 `Infinity` 컨테이너(~3.5GiB RAM)를 제거할 수 있어 M1 16GiB 메모리 압박이 크게 줄고, ONNX 양자화·노드명 패치 관리가 사라집니다.
*   **Cons**: 시드 적재·통합 테스트·5-버킷 정량 벤치마크 반복 실행마다 외부 API 과금이 누적됩니다. 임베딩은 서로 다른 모델 간 벡터 공간이 호환되지 않아 타 모델 폴백 시 벡터 유사도 비교가 성립하지 않으며, 리랭커는 벤더별 점수 분포가 달라 `RERANK_SCORE_THRESHOLD=0.35` 임계치 기준이 깨집니다.
*   **Reason for Rejection**: 반복 검증 비용을 0원으로 유지하고 벡터 공간·`0.35` 리랭크 컷오프 일관성을 지키기 위해 자체 호스팅 `Infinity`를 채택하고 타 모델 폴백을 금지합니다.

### Alternative 3: ML 장애 시 비대칭 강등 (Lexical-only / RRF 우회)

*   **Pros**: `Infinity`가 다운된 동안에도 `tsvector` + `pg_bigm` 2채널 검색으로 부분 응답을 계속 제공할 수 있습니다.
*   **Cons**: 의미 검색과 Cross-Encoder 리랭킹 컷오프가 동시에 빠지면서 부정 질의 기권(`Negative Abstention`) 임계치가 깨지고 무관한 청크가 LLM 컨텍스트에 유입되어 오답 위험이 증가합니다.
*   **Reason for Rejection**: 부정확한 검색 근거로 오답을 생성하는 것보다 RAG 도구만 `RAG_SERVICE_UNAVAILABLE`로 Fail-Closed 처리하고 단순 채팅·MCP RDB 가용성을 유지하는 쪽이 운영 신뢰성에 부합합니다.

### Alternative 4: LiteLLM PostgreSQL DB 모드 및 이중 Langfuse 콜백

*   **Pros**: LiteLLM 가상키, 팀별 예산 대시보드 UI, 프록시 레벨 자동 Langfuse 로깅을 별도 코드 없이 활성화할 수 있습니다.
*   **Cons**: LiteLLM 전용 DB 스키마·마이그레이션과 추가 커넥션 풀 압박이 생기고, `api`의 LangGraph `@observe()` 트레이스와 LiteLLM 측 콜백이 분리·중복된 Span을 생성해 단일 `trace_id` 추적이 깨집니다.
*   **Reason for Rejection**: Config-Only + Redis 모드와 `api` 단일 Langfuse v5 OTel(`LiteLLMAwareCallbackHandler`) 조합으로 DB 부담과 중복 Span을 제거하면서 실제 모델명·비용 귀속을 달성합니다.

### Alternative 5: Redis Streams 이벤트 브로커 + Redis Pub/Sub 아웃박스 웨이크업

*   **Pros**: 분산 락과 LiteLLM 용도로 띄운 Redis 컨테이너를 재사용하므로 RabbitMQ 컨테이너(~300MiB RAM)를 추가하지 않아도 됩니다.
*   **Cons**: PostgreSQL Outbox와 Redis Streams 사이에 이중 내구성 상태 머신이 생기고(AOF 유실 창, `MAXLEN` 트리밍 시 미소비 이벤트 유실 위험), 단일 Redis 인스턴스 내부에서 휘발성 락(`noeviction`)·게이트웨이 상태·영속 이벤트 스트림의 메모리 정책이 충돌합니다.
*   **Reason for Rejection**: 이벤트 전달 내구성과 고정 재시도·DLQ·`rag.index.delete` 전용 큐 격리를 보장하기 위해 Redis Streams를 폐기하고 전용 브로커(`RabbitMQ`, 브로커 `Protocol` 추상화)를 채택합니다.

### Alternative 6: 6~7컨테이너 최소 HPA 단순화 (`rabbitmq`·`outbox-relay`·`retrieval-service`·스키마 격리 보류)

*   **Pros**: 컨테이너 수와 로컬 RAM 사용량(~500~700MiB)을 줄이고, 네트워크 홉·브로커 운영·장애 디버깅 표면을 축소할 수 있습니다.
*   **Cons**: `api`와 검색·색인 계층이 다시 같은 DB 스키마·모듈에 결합되고, 이벤트 기반 도메인 분리·브로커 추상 경계·독립 검색 서비스 격리를 실증하지 못합니다.
*   **Reason for Rejection**: `ops`/`knowledge` 교차 스키마 접근 금지, 이벤트 기반 도메인 분리, 독립 `retrieval-service`는 v4.0 아키텍처의 명시적 목표이므로 10컨테이너 구성을 유지하되 단조 버전 정합성·`rag.index.delete` 전용 큐·PgBouncer 무분기 호환·90s 종료 드레인 계약을 스펙에 함께 반영합니다.

### Alternative 7: `api` 측 `ops` DB 동기 삭제 재검증 필터

*   **Pros**: `rag-worker`가 삭제 이벤트를 소비하기 전 수 초 사이에도 `api`가 `retrieval-service` 결과를 자기 `ops` DB와 대조해 삭제 문서를 즉시 걸러낼 수 있습니다.
*   **Cons**: 검색 결과의 정합성 책임을 다시 `api`로 끌어와 `ops`와 `knowledge` 간 도메인 결합을 복원하고, 모든 RAG 호출마다 추가 DB 쿼리를 유발합니다.
*   **Reason for Rejection**: 검색 도메인 특성상 `rag.index.delete` 전용 큐를 통한 5s 이내 최종 일관성(API 측 동기 재검증 없음)으로 충분하며, 도메인 재결합을 피하기 위해 채택하지 않습니다.

### Alternative 8: `ops.thread_leases` PostgreSQL 리스 테이블 (분산 락 백엔드 대체)

*   **Pros**: Redis 장애가 채팅 스레드 락 가용성에 영향을 주지 않고, `redis` 컨테이너를 LiteLLM 전용으로 축소할 수 있습니다.
*   **Cons**: 10s 주기 하트비트 갱신이 PostgreSQL 쓰기 부하·MVCC dead tuple을 지속 생성하고, `ops` DB 커넥션 풀 예산을 락 갱신이 소모합니다.
*   **Reason for Rejection**: TTL 만료와 원자적 Lua CAS를 지원하는 `RedisThreadLock`을 채택하고, 단조 시계 자가 펜싱·`/ready` 분리·로컬 `64MiB`/DB 분리 및 운영 K8s `redis-lock`/`redis-gateway` 물리 분리로 OOM과 운명 공유 위험을 해소합니다.

### Alternative 9: 200KiB 초과 대응용 S3/MinIO Claim-Check 구현

*   **Pros**: 256KiB를 넘는 대형 규정 문서나 첨부 본문도 브로커 메시지 크기 제한 없이 전달할 수 있습니다.
*   **Cons**: 교차 스키마 접근 금지 조건에서 `rag-worker`가 원본을 읽으려면 11번째 스토리지 컨테이너(MinIO)를 띄우거나 `api`로 역방향 HTTP 콜백을 두어 순환 의존을 만들어야 합니다.
*   **Reason for Rejection**: 사내 게시판·규정 마크다운 텍스트 규모에서는 `ensure_ascii=False` + UTF-8 `<= 200KiB (204,800 bytes)` 단일 검증(`413`)으로 브로커 및 AWS SNS/SQS 256KiB 제한을 충족하므로, Claim-Check는 `Scaling Limits` 확장 경로로만 문서화합니다.

### Alternative 10: HPA `DB pool utilization` 스케일아웃 트리거

*   **Pros**: DB 커넥션 대기 증가를 단일 오토스케일링 지표로 즉시 감지할 수 있습니다.
*   **Cons**: DB 슬로우 쿼리나 락 경합으로 풀이 차오를 때 HPA가 `api` 파드를 늘려 총 DB 커넥션 요청을 더 증가시키는 Positive Feedback Loop를 유발해 장애를 악화시킵니다.
*   **Reason for Rejection**: HPA 트리거에서 DB 풀 지표를 제외하고, 풀 포화 시 즉시 `503` 백프레셔로 응답하며 HPA는 CPU/Memory와 `/metrics` 활성 SSE 연결 수 기준으로만 동작하도록 설계합니다.

### Alternative 11: Prometheus/Grafana 모니터링 서버 스택 v4.0 포함

*   **Pros**: 로컬 Compose에서 대시보드와 알람 규칙까지 즉시 시각화할 수 있습니다.
*   **Cons**: Prometheus·Grafana 컨테이너 추가로 로컬 10컨테이너 `< 6.5GiB` RAM 예산과 설정 복잡도가 증가하며, 핵심 아키텍처 전환에서 초점이 분산됩니다.
*   **Reason for Rejection**: 모니터링 서버 스택은 후속 운영 확장으로 분리하고, v4.0에서는 운영 HPA 설계와의 연결점인 `api` 경량 `GET /metrics` 노출까지만 포함합니다.

### Alternative 12: 백그라운드 프로필 추출용 분산 락 (Redis `user_id` 락 / `pg_advisory_xact_lock`)

*   **Pros**: 동일 사용자의 연속 턴 간 백그라운드 프로필 업서트와 삭제를 명시적으로 직렬화할 수 있습니다.
*   **Cons**: Redis `user_id` 락은 Redis에 세 번째 키 클래스와 TTL 관리 표면을 추가합니다. `ops_pool` 트랜잭션 기반 `pg_advisory_xact_lock`은 `autocommit=True` 별도 풀(`langgraph_pool`)을 사용하는 `AsyncPostgresStore`와 크로스 풀 중첩 점유·연쇄 고갈 위험을 유발하며, `DELETE /api/v1/memory/{user_id}`까지 직렬화하려면 별도 툼스톤 스키마까지 파생됩니다.
*   **Reason for Rejection**: 5개 화이트리스트 슬롯 KV의 `AsyncPostgresStore.aput`(`index=False`)은 PostgreSQL 행 단위 `ON CONFLICT DO UPDATE`로 이미 다중 레플리카 원자적(last-writer-wins)이므로 별도 분산 락을 채택하지 않고 네이티브 업서트에 위임합니다.

### Alternative 13: `rag-worker` · `retrieval-service`의 `Infinity` 직접 호출 (LiteLLM ML 경유 제거)

*   **Pros**: `Infinity`가 OpenAI 호환 `/embeddings`와 Cohere 호환 `/rerank`를 네이티브 제공하므로, 직접 호출 시 1024차원 벡터 배치의 이중 HTTP 직렬화 홉, `LiteLLM` 장애 시 RAG 동반 중단(SPOF), 운영 `litellm-ml` Deployment 및 ML 별칭 키 분리 오버헤드를 없앨 수 있습니다.
*   **Cons**: 모든 LLM·임베딩·리랭킹 호출을 단일 AI 게이트웨이(LiteLLM Proxy)로 통합 관리하고 모델 별칭·엔드포인트 전환·레이트 제어를 `litellm_config.yaml` 한 곳에서 통제하는 v4.0 요구사항을 충족하지 못하며, 추후 `Infinity`에서 TEI·GPU 클러스터 등으로 전환할 때 각 소비자 서비스 설정을 개별 변경해야 합니다.
*   **Reason for Rejection**: 모든 AI 추론 호출의 LiteLLM Proxy 단일 경유를 핵심 아키텍처 불변식으로 유지하되, 이중 홉의 부작용을 최소화하기 위해 ML 별칭 `num_retries: 0` 고정, 4홉 연쇄 타임아웃 예산 표 고정, 로컬 단일 키·단일 네트워크 유지(운영 K8s에서만 `litellm-ml` 및 키 분리)를 병행합니다.

## Risks & Mitigations

### 장애 모드 및 완화 전략 (Failure-Mode Matrix)

| 장애 시나리오 | 영향 범위 | 감지 수단 | 완화 · 복구 동작 |
| :--- | :--- | :--- | :--- |
| **주 LLM 프로바이더 `429/503/504` (Pre-Stream)** | 채팅 지연 | LiteLLM 라우터 로그, Langfuse 실제 모델명 | `ops-fast`/`ops-main` 모두 Gemini 단독 체인의 대체 모델(`ops-fast-fallback`/`ops-main-fallback`)로 자동 전환; Redis 쿨다운 적용; `x-litellm-model-name` 헤더 기반 Langfuse 실제 모델명 귀속 |
| **LLM Mid-Stream 단절 / 조기 EOF** | 단일 턴 중단 | `ChatOpenAI(require_finish_signal=True)` | 재시도 없이 `event: error`(`code="stream_interrupted"`, `retryable=true`, `partial=true`) 반환 및 락 해제 |
| **LiteLLM Proxy 자체 장애 또는 포화** | LLM 채팅 및 RAG 검색·색인 중단 | `litellm` `/health/readiness`, `api`/`retrieval-service` 5xx 로그 | 채팅은 `event: error (retryable=true)` 반환, RAG는 `RAG_SERVICE_UNAVAILABLE` Fail-Closed, `rag-worker`는 Retry 큐·DLQ 격리; 운영 K8s는 `litellm-llm`/`litellm-ml` 무상태 다중 레플리카 분리 |
| **`Infinity` 또는 `retrieval-service` 전면 장애** | RAG 검색만 중단 | `retrieval-service` HTTP 5xx/타임아웃, `api_rag_unavailable_total` | `api` `/ready` `200` 유지, 단순 채팅·MCP RDB 정상; RAG 도구는 `RAG_SERVICE_UNAVAILABLE` Fail-Closed 반환(재시도 루프·허위 `NO_RELEVANT_DOCUMENTS` 안내 방지) |
| **RabbitMQ 일시 장애** | 색인 지연 (CRUD 정상) | `outbox-relay` 연결 오류 로그, `sync-status` `outbox_pending` 증가 | `api` CRUD는 `ops.domain_outbox`에 계속 커밋; `outbox-relay`는 미시작 배치 `PENDING` 복원 및 `1s → 15s` 지수 백오프 후 복구 시 자동 재발행 |
| **대량 `UPSERT` 백로그 중 문서 `DELETE`** | 삭제 반영 지연 위험 | RabbitMQ UI(`15672`) `rag.index.upsert` vs `rag.index.delete` 깊이 | 라우팅 키 `ops.knowledge.delete`가 전용 큐 `rag.index.delete`와 독립 소비자로 우회해 ML 추론 없이 `<= 5s` 내 비활성화 및 tombstone 갱신 |
| **`rag-worker` 크래시 또는 역순 메시지 도착** | 중복/역전/유실 위험 | `rag.index.dlq` 깊이(RabbitMQ UI `15672`), `knowledge.source_sync_state` | 메인 Quorum Queue DLX(`rag.index.dlq`, `at-least-once` + `reject-publish`) + 고정 TTL Retry 큐 + `(source_version, op_rank)` 비교·`FOR UPDATE`로 유실·역전 차단(워커 OOM/SIGKILL 직접 DLQ 이관 시 `source_sync_state`는 갱신되지 않으며 `seed_data --wait`는 타임아웃으로 감지) |
| **Redis 장애 또는 락 하트비트 소유권 상실** | 채팅 쓰기 진입/진행 중단 (CRUD·조회 정상) | `api_lock_lost_total`, `api_lock_backend_unavailable_total` | `api` `/ready` `200` 유지(CRUD·이력·BFF 무영향); 채팅 쓰기 진입은 `503 (lock_backend_unavailable)`; 실행 중 턴은 `socket_timeout=2s`/단조 데드라인(`-5s`) 초과 시 즉시 취소 및 `event: error (lock_lost)` |
| **외부 Webhook 전송 직후 `lock_lost` / 프로세스 크래시** | 중복 알림 가능성 (At-Least-Once) | `mcp-server` Webhook 로그, `X-Idempotency-Key` | 결정적 `X-Idempotency-Key` 헤더를 항상 부여하되, 해당 헤더를 미지원하는 외부 Webhook(Slack/Discord)이나 Mock 모드에서는 재시도 시 중복 수신 가능성을 잔존 리스크로 수용 |
| **PostgreSQL 커넥션 풀 포화** | DB 요청 지연 | `api_db_pool_exhausted_total` | HPA 스케일아웃 미발동; 풀 획득 타임아웃 시 즉시 `503 Retry-After: 5` 백프레셔 반환 |
| **`api` 파드 롤링 배포 / HPA 스케일 인 (`SIGTERM`)** | 활성 SSE 단절 위험 | `handle_exit` 로그, `api_active_sse_connections` | 즉시 `/ready 503` + `preStop 5s` + `lame_duck 5s` + 55s SSE 드레인(`server_shutdown`) + 10s BG 프로필 + 5s 정리(`80s < 90s`), 정상 드레인 경로에서 `SIGKILL` 없이 종료 |

### 구조적·운영 복잡도 리스크 및 완화

*   **10컨테이너 로컬 운영 복잡도**: 원샷 `migration` 서비스 의존성(`service_completed_successfully`), `scripts/seed_data.py --wait` 자동화, `127.0.0.1` 루프백 포트 바인딩으로 단일 Python 서비스 호스트 디버깅과 전체 스택 기동을 단순화합니다.
*   **단일 PostgreSQL 17 공유 경합 (`ops` ↔ `knowledge`)**: 고빈도 LangGraph 체크포인트 쓰기(`ops`)와 HNSW/GIN 인덱스 유지·벡터 스캔(`knowledge`)이 동일 CPU·WAL·`shared_buffers`를 공유합니다. 로컬에서는 총 풀 상한(`<= 30`, 2x `<= 44`)과 `PUBLISHED` `payload_json = NULL` 정리로 압력을 억제하며, 운영에서 WAL 지연 또는 검색 p95 초과 시 스키마 분리 덕분에 코드 수정 없이 `KNOWLEDGE_DB_DSN`만 별도 PG 인스턴스로 물리 분리합니다.
*   **INT8 양자화 정확도 변동**: `Open Question 1` 실측 게이트에서 `SCENARIO2_QUERY` Top-2 순위와 `[0.0, 1.0]` Sigmoid 분포를 검증하고, 최종 5-버킷 골든셋 벤치마크로 회귀를 확인합니다.
*   **최종 일관성 삭제 지연 창**: `DELETE` 응답 직후 `rag-worker`가 `rag.index.delete`를 소비하기 전 수 초 사이 검색 결과에 삭제 문서가 일시 노출될 수 있습니다. 전용 큐 격리로 지연 창을 `<= 5s`로 제한합니다.
*   **`DELETE /api/v1/memory/{user_id}`와 백그라운드 프로필 추출 간 초단기 경합**: 별도 분산 락을 제거했으므로(`Alternative 12`), 직전 턴 종료 직후 1~2초 안에 사용자가 프로필 삭제를 실행하면 진행 중인 추출 태스크가 삭제된 슬롯을 재기록할 수 있습니다. 허용 슬롯 5종 비민감 선호 정보로 범위가 한정되므로 알려진 한계로 수용하며, 엄격한 즉각 삭제 보장이 필요해지면 삭제 타임스탬프 비교 가드로 확장합니다.

---

## Non-Functional Requirements

### Security & Privacy

*   **최소 권한 DB Role 및 스키마 격리**: `ops_api_rw`(`ops.*`), `knowledge_rw`(`knowledge.*` + `extensions` `USAGE`), `mcp_readonly`(`ops` 스키마 `USAGE` + 활성 VIEW 3종 `SELECT` 전용)를 분리하고 `public` 권한을 회수합니다.
*   **서비스 간 내부 인증 및 네트워크 격리**: `retrieval-service:8002`(`INTERNAL_API_TOKEN` Bearer), `mcp-server:8001`(`MCP_API_TOKEN` Bearer), `litellm:4000`(`LITELLM_MASTER_KEY` Bearer)는 운영 환경에서 클러스터 내부망 전용으로 배치합니다. `infinity:7997`은 운영 K8s `NetworkPolicy`로 `litellm` 파드에서만 접근을 허용합니다. 운영 K8s에서 `litellm-llm`과 `litellm-ml`은 별도 API 키(`LITELLM_LLM_KEY` vs `LITELLM_ML_KEY`)를 분리하고, 로컬 Config-Only 단일 마스터 키 공유는 로컬 개발 환경 잔존 리스크로 명시합니다.
*   **엔드포인트 보호 및 프로덕션 가드**:
    *   `X-Admin-Key`(`ADMIN_API_KEY`) 보호 대상: `POST/PUT/DELETE /api/v1/posts`, `POST/DELETE /api/v1/policies`.
    *   `GET /metrics`: 운영 Ingress에서 외부 경로 차단(클러스터 내부 스크랩 전용).
    *   `GET /api/v1/rag/sync-status`: raw 예외 스택(`last_error`) 대신 표준화 오류 코드(`last_error_code`)만 노출.
    *   `APP_ENV=production` 시 기동 차단(`RuntimeError`): `api`의 `DEFAULT_USER_ID` 폴백 및 `retrieval-service`의 `ALLOW_EVAL_SEARCH_MODE=true` 차단과 함께, 모든 서비스 기동 검증에서 기본 개발 시크릿(`ADMIN_API_KEY`, `INTERNAL_API_TOKEN`, `MCP_API_TOKEN`, `LITELLM_MASTER_KEY`)의 공백 또는 `dev-` 접두사 값을 거부합니다.
*   **외부 요청 및 LLM 입력 방어**: `thread_id`와 `/api/v1/memory/{user_id}` 소유권 검증(IDOR 차단), `api` 도구 래퍼(`app/ops/agent/tools.py`)에서의 `get_employee_profile` 사번(`emp_code`) 서버 강제 주입, `<untrusted_retrieved_data>`/`<untrusted_profile>` 데이터 블록 격리, `Background Profile Extractor`의 `HumanMessage` 원문 한정 입력, Webhook `channel_key` allowlist + `follow_redirects=False` + `5s` 타임아웃을 적용합니다.
*   **비용 및 남용 방지**: `litellm_config.yaml` 별칭별 RPM/TPM 상한과 운영 L7 Ingress/API Gateway HTTP Rate Limit으로 이중 방어합니다.

### Performance, Memory & Latency Budgets

*   **로컬 M1(16GiB RAM) 자원·지연 예산**: 10컨테이너 합계 `< 6.5GiB` RAM(`Infinity` 단독 `< 4.0GiB`, 나머지 9컨테이너 실측 합계 `< 2.8GiB` — `litellm` 실측 `~581MiB` 및 `rag-worker` `~569MiB`·`retrieval-service` `~594MiB` 포함; 2-레플리카 `api` 동시 기동 시 `< 6.8GiB`), `Infinity` 워밍 후 기동 `< 60s`, 단일 리랭킹(`RERANK_TOP_K=12`) p95 `< 2.0s`.
*   **로컬 컨테이너 메모리 가드**: `litellm --num_workers 1`(`mem_limit: 1g`, 실측 `~581MiB`), `rag-worker`·`retrieval-service`(`mem_limit: 768m`, `kiwipiepy==0.26.0` `cong` 모델 실측 `~569MiB` / `~594MiB`), `rabbitmq` `vm_memory_high_watermark` `256MiB`(`mem_limit: 512m`), `redis` `maxmemory 64mb`(`mem_limit: 128m`), 모든 Python 서비스 `MALLOC_ARENA_MAX=2` 및 `Kiwi(model_type="cong", num_workers=1)`를 적용합니다.
*   **연결 풀·동시성·크기 상한**: 로컬 1x PG 풀 합계 `<= 30 / 100`, 2x `api` `<= 44 / 100`. `rag-worker` `EMBED_MAX_CONCURRENCY=1` 및 `EMBED_BATCH_SIZE=16`. 이벤트 봉투 UTF-8 `<= 200KiB (204,800 bytes)`. `api` 종료 유예 `90s`(내부 비중첩 예산 `80s < 90s`).

### Rollout, Migration & Rollback

*   **로컬 v3.0 → v4.0 전환**: 기존 v3.0 볼륨(`public` 스키마)은 인플레이스 이관하지 않고 `docker compose down -v` 클린 리셋 후 `scripts/prepare_infinity_onnx.py`로 호스트 `./.cache/infinity_onnx` 생성(호스트 바인드 마운트이므로 `down -v` 시에도 캐시 보존) → `migration` 원샷 실행 → `scripts/seed_data.py --wait` 재적재를 표준 절차로 삼습니다.
*   **선행 게이트 기반 단계 전환**: 레거시 `app/rag/ml_models.py` 삭제는 사전 양자화 캐시 실측 게이트(Open Question 1) 통과 후 완료했습니다. `ChatOpenAI → LiteLLM → Gemini` 전환 역시 경계 스모크 게이트(Open Question 2) 통과 후 진행했습니다.
*   **롤백 및 DLQ 복구**: 하위 호환 스키마·이벤트 계약이 유지되는 운영 배포에서는 `api`가 Stateless + PgBouncer 무분기 구조이므로 이전 이미지 태그로 즉시 롤백 가능합니다. `rag.index.dlq`에 격리된 메시지는 장애 복구 후 RabbitMQ Management UI(`15672`) 또는 Shovel로 원래 메인 큐(`rag.index.upsert` / `rag.index.delete`)에 재주입합니다.

### Scaling Limits & Future Improvements

*   **200KiB 초과 대용량 문서 (Claim-Check)**: 규정 문서나 첨부 본문이 `200KiB`를 초과해야 하는 단계에 도달하면 `ops`가 오브젝트 스토리지에 스냅샷을 업로드하고 이벤트에 URI와 해시만 싣는 Claim-Check 패턴으로 확장합니다.
*   **추론 처리량 한계 (GPU 추론 분리)**: CPU 기반 `Infinity`에서 동시 RAG 검색이 `~3~5 QPS`(설계 추정치)를 넘거나 리랭킹 p95 SLO(`2.0s`)를 초과하면 `infinity-embed`와 `infinity-rerank`를 GPU 노드풀(`Infinity` CUDA 또는 HuggingFace TEI)로 분리합니다(`litellm_config.yaml`의 `api_base`만 변경).
*   **검색 코퍼스 및 단일 PG17 분리 한계**: 활성 청크가 `10만~50만 건`(설계 추정치)을 초과하거나 단일 PG17의 `ops`↔`knowledge` WAL·버퍼 경합이 p95를 위협하면 먼저 `KNOWLEDGE_DB_DSN`을 독립 PG 인스턴스로 분리하고, 이후 `HybridRetriever` `Protocol` 구현체를 ParadeDB 또는 OpenSearch로 교체합니다.
*   **운영 배포 최적화·클라우드 어댑터·관측·인증 확장**: 운영 K8s용 멀티타깃 `Dockerfile`(`api`/`relay`/`worker`/`retrieval` 의존성 그룹 분리), `EventPublisher`/`EventConsumer` `Protocol`의 `AWS SNS+SQS` 구현체, Prometheus/Grafana 서버 스택, `get_current_user` OIDC/JWT 교체, 벡터 기반 에피소드 장기 기억, Self-Hosted Langfuse 클러스터(`LANGFUSE_BASE_URL` 전환)는 후속 확장으로 진행합니다.

---

## Detailed Implementation Plan

본 섹션은 [implementation-plan.md](../implementation-plan.md)의 미변경 v3.0 도메인·LangGraph·시드 계약을 계승하면서, v4.0 전환에 필요한 변경 사항을 **4개 하위 섹션**(1. 전체 파일 변경 목록, 2. 핵심 스키마·설정·API·브로커 계약, 3. Phase 1~5 실행 로드맵, 4. 검증 계획 및 테스트 격리 절차)으로 정의합니다.

### 1. 전체 파일 변경 목록 및 변경 근거

#### A. 인프라 · 컨테이너 · 의존성 · 설정

1.  **[`pyproject.toml`](../../pyproject.toml) (`[Refactor]`) & [`uv.lock`](../../uv.lock) (`[Refactor]`)**
    *   **Phase 1 변경**: `langchain-google-genai` 제거; 런타임 기본 의존성에 `langchain-openai>=1.8.10`(`langchain-core>=1.9.3` 기반 `require_finish_signal` 지원; 현 `uv.lock`은 `1.9.5`), `redis[hiredis]>=5.2`, `prometheus-client>=0.21` 추가; `[dependency-groups] dev`에 `ruff>=0.11` 추가; `[tool.pytest.ini_options] markers`에 `multi_replica`, `infra_chaos` 추가.
    *   **Phase 2-A 시작 시 변경**: `[project.optional-dependencies]` `ml-prep` 그룹(`optimum[onnxruntime]>=1.24`, `onnx>=1.17`, `huggingface-hub>=0.28`, `transformers>=4.49`, `torch>=2.0` — macOS M1 호스트 ONNX export 호환을 위해 `ml-prep` 항목에는 `sys_platform` 마커를 제거하고, Linux CPU 휠 분리는 `[tool.uv.sources]`의 `marker = "sys_platform == 'linux'"`만 유지)을 선선언하고 `uv lock`을 동기화합니다(런타임 기본 ML 의존성은 게이트 통과 전까지 유지).
    *   **Phase 2-A 게이트 통과 직후 변경**: 런타임 기본 `dependencies`에서 `sentence-transformers[onnx]`, `optimum[onnxruntime]`, `torch` 3종을 제거하고 `uv lock`을 재동기화합니다.
    *   **Phase 2-B 변경**: 런타임 기본 의존성에 `aio-pika>=9.5` 추가 후 `uv lock` 동기화.
2.  **[`Dockerfile`](../../Dockerfile) (`[Refactor]`)**
    *   `PATH="/app/.venv/bin:$PATH"`, `MALLOC_ARENA_MAX=2` 설정, 불필요한 `HF_HOME=/root/.cache/huggingface` 제거, `CMD ["python", "-m", "app.ops.server"]`로 Python을 직접 PID 1 실행.
    *   `app/`, `migrations/`, `scripts/`, `data/`를 복사하며 **4개 앱 서비스(`api`, `outbox-relay`, `rag-worker`, `retrieval-service`)**가 이 이미지를 `command`만 달리해 재사용합니다.
3.  **[`docker-compose.yml`](../../docker-compose.yml) (`[Refactor]`)**
    *   기존 2컨테이너(`postgres`, `api`, `hf_cache` 볼륨 제거)에서 10개 상주 서비스 + 원샷 `migration` 서비스(`command: ["python", "-m", "migrations.runner"]`) + 선택 2-레플리카 테스트 서비스 `api-2`(`profiles: ["multi-replica"]`, `127.0.0.1:8003:8000`)로 확장합니다.
    *   로컬 호스트 CLI·`pytest`·단일 서비스 디버깅(`docker compose up -d postgres redis rabbitmq litellm infinity`)을 지원하기 위해 내부 서비스 포트는 `127.0.0.1` 루프백에만 바인딩합니다(`profiles: ["infra"]` 미사용).
    *   **이미지·커맨드·메모리 가드 확정**:
        *   `postgres`: `127.0.0.1:${POSTGRES_HOST_PORT:-5432}:5432`, `mem_limit: 512m`, 환경변수 `POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_DB`, `OPS_API_RW_PASSWORD`, `KNOWLEDGE_RW_PASSWORD`, `MCP_RO_PASSWORD` 전달.
        *   `migration`: 원샷 서비스(`command: ["python", "-m", "migrations.runner"]`), `depends_on`: `postgres` (`service_healthy`), 환경변수 `MIGRATION_DB_DSN`.
        *   `redis`: `redis:7.4-alpine`(ARM64/AMD64 검증), `127.0.0.1:${REDIS_HOST_PORT:-6379}:6379`, `mem_limit: 128m`, `command: ["redis-server", "--appendonly", "no", "--save", "", "--maxmemory", "64mb", "--maxmemory-policy", "noeviction"]`.
        *   `rabbitmq`: `rabbitmq:3.13-management-alpine`(ARM64/AMD64 검증), `127.0.0.1:5672:5672`, `127.0.0.1:15672:15672`, `mem_limit: 512m`, `RABBITMQ_DEFAULT_USER`, `RABBITMQ_DEFAULT_PASS`, `RABBITMQ_DEFAULT_VHOST=ops_flow`, 볼륨 `./docker/rabbitmq/rabbitmq.conf:/etc/rabbitmq/rabbitmq.conf:ro`.
        *   `litellm`: `ghcr.io/berriai/litellm:v1.113.5`(ARM64/AMD64 검증), `127.0.0.1:${LITELLM_HOST_PORT:-4000}:4000`, `mem_limit: 1g`(실측 `~581MiB`), `MALLOC_ARENA_MAX=2`, `depends_on`: `redis` (`service_healthy`), `./docker/litellm/litellm_config.yaml:/app/config.yaml:ro`, `command: ["--config", "/app/config.yaml", "--port", "4000", "--num_workers", "1"]`, 헬스체크 `/health/liveliness`·`/health/readiness`.
        *   `infinity`: `michaelf34/infinity:0.0.80`(Docker Hub 레지스트리 `linux/arm64` + `linux/amd64` multi-arch 매니페스트 검증 완료), 포트 내부 전용 `7997`, `mem_limit: 4g`, 볼륨 `./.cache/infinity_onnx:/models:ro`, 환경변수 `HF_HUB_OFFLINE=1`, `HF_HOME=/tmp/hf`, `TMPDIR=/tmp`, `OMP_NUM_THREADS=4`, `MALLOC_ARENA_MAX=2`, `DO_NOT_TRACK=1`, `INFINITY_ONNX_DISABLE_OPTIMIZE=true`, `INFINITY_MODEL_WARMUP=false`, `INFINITY_BATCH_SIZE=16;12`, `command: ["v2", "--engine", "optimum", "--device", "cpu", "--model-id", "/models/bge-m3", "--served-model-name", "BAAI/bge-m3", "--model-id", "/models/bge-reranker-v2-m3", "--served-model-name", "BAAI/bge-reranker-v2-m3", "--url-prefix", "", "--port", "7997"]`.
        *   `api` (및 `api-2`): `${API_HOST_PORT:-8000}:8000` (`api-2`: `127.0.0.1:8003:8000`), `stop_grace_period: 90s`, `mem_limit: 512m`, `depends_on`: `postgres` (`service_healthy`), `redis` (`service_healthy`), `migration` (`service_completed_successfully`), `mcp-server` (`service_healthy` — Phase 3+ 기동 순서 안정화; `api` 런타임 `/ready`에는 `mcp-server`를 포함하지 않아 장애 운명 공유는 차단), `MCP_ENABLED=${MCP_ENABLED:-true}`; 헬스체크 `python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=3)"`.
        *   `outbox-relay`: `command: ["python", "-m", "app.relay.main"]`, `stop_grace_period: 15s`, `mem_limit: 256m`, `HEARTBEAT_PATH=/tmp/relay.heartbeat`, `depends_on`: `postgres` (`service_healthy`), `migration` (`service_completed_successfully`), `rabbitmq` (`service_healthy`), Heartbeat 파일(`/tmp/relay.heartbeat`, `<= 30s`) 헬스체크.
        *   `rag-worker`: `command: ["python", "-m", "app.knowledge.worker.main"]`, `stop_grace_period: 30s`, `mem_limit: 768m`(Kiwi `cong` 실측 `~569MiB`), `HEARTBEAT_PATH=/tmp/worker.heartbeat`, `depends_on`: `postgres` (`service_healthy`), `migration` (`service_completed_successfully`), `rabbitmq` (`service_healthy`), `litellm` (`service_healthy`), Heartbeat 파일(`/tmp/worker.heartbeat`, `<= 30s`) 헬스체크.
        *   `retrieval-service`: `command: ["uvicorn", "app.knowledge.api.main:app", "--host", "0.0.0.0", "--port", "8002"]`, `127.0.0.1:8002:8002`, `mem_limit: 768m`(Kiwi `cong` 실측 `~594MiB`), `depends_on`: `postgres` (`service_healthy`), `migration` (`service_completed_successfully`).
        *   `mcp-server`: `build: ./mcp_server`, `127.0.0.1:8001:8001`, `mem_limit: 256m`, `WEBHOOK_CHANNELS_JSON=${WEBHOOK_CHANNELS_JSON:-}`(빈 문자열 시 코드 기본 allowlist 폴백), `depends_on`: `postgres` (`service_healthy`), `migration` (`service_completed_successfully`).
4.  **[`.env.example`](../../.env.example) (`[Refactor]`)**: 섹션 2 환경변수 표의 사용자 설정 핵심 키와 일치시킵니다(컨테이너 내부 런타임 튜닝 플래그 `MALLOC_ARENA_MAX`·`DO_NOT_TRACK`·`INFINITY_*`는 `Dockerfile`/`docker-compose.yml`에 고정하고, 선택 코드 기본값 오버라이드 `SERVICE_NAME`·`RABBITMQ_MGMT_PORT`·`MCP_HOST`·`MCP_PORT`·`NAGER_API_BASE_URL`·`EVAL_MODEL_PRICING_JSON`은 `.env.example`에서 생략).
5.  **[`.gitignore`](../../.gitignore) (`[Create]`)**, **[`.dockerignore`](../../.dockerignore) (`[Refactor]`)**, **[`docker/rabbitmq/rabbitmq.conf`](../../docker/rabbitmq/rabbitmq.conf) (`[Create]`)**, **[`docker/postgres/Dockerfile`](../../docker/postgres/Dockerfile) (`[Keep]`)**, **[`docker/postgres/postgresql.conf`](../../docker/postgres/postgresql.conf) (`[Keep]`)**:
    *   `.gitignore`: `.cache/`, `.venv/`, `.env`, `.pytest_cache/`, `.ruff_cache/`, `__pycache__/` 포함.
    *   `.dockerignore`: 기존 항목에 `.cache`와 `.ruff_cache`를 추가해 `~2GiB` 호스트 ONNX 캐시가 루트 Docker 빌드 컨텍스트로 전송되지 않게 차단.
    *   `docker/rabbitmq/rabbitmq.conf`: `vm_memory_high_watermark.absolute = 256MiB` 고정(셸 이스케이프 취약한 `ERL_ARGS` 제거).
    *   PostgreSQL 기반(`pgvector 0.8.0` + `pg_bigm v1.2-20240606` + `max_connections=100`) 유지.
6.  **[`docker/postgres/01-init-roles.sh`](../../docker/postgres/01-init-roles.sh) (`[Refactor]`)**
    *   `app_rw` 폐기; `ops_api_rw`(`OPS_API_RW_PASSWORD`), `knowledge_rw`(`KNOWLEDGE_RW_PASSWORD`), `mcp_readonly`(`MCP_RO_PASSWORD`) 3개 Role 생성.
    *   `ops_flow`, `ops_flow_test` 양 DB에 개별 DDL 문장 `CREATE SCHEMA IF NOT EXISTS ops; CREATE SCHEMA IF NOT EXISTS knowledge; CREATE SCHEMA IF NOT EXISTS extensions;`, `CREATE EXTENSION IF NOT EXISTS vector SCHEMA extensions;`, `CREATE EXTENSION IF NOT EXISTS pg_bigm SCHEMA extensions;`, `REVOKE ALL ON SCHEMA public FROM PUBLIC;`, `GRANT CONNECT ON DATABASE "${db}" TO ops_api_rw, knowledge_rw, mcp_readonly;`, `GRANT USAGE ON SCHEMA ops TO ops_api_rw, mcp_readonly;`, `GRANT USAGE ON SCHEMA knowledge, extensions TO knowledge_rw;` 실행.
    *   **Role별 개별 `ALTER ROLE` 문 실행** (세션 `SET` 혼용 금지):
        ```sql
        ALTER ROLE ops_api_rw SET search_path = ops;
        ALTER ROLE ops_api_rw SET statement_timeout = '15s';
        ALTER ROLE ops_api_rw SET idle_in_transaction_session_timeout = '30s';
        ALTER ROLE knowledge_rw SET search_path = knowledge, extensions;
        ALTER ROLE knowledge_rw SET statement_timeout = '15s';
        ALTER ROLE knowledge_rw SET idle_in_transaction_session_timeout = '30s';
        ALTER ROLE mcp_readonly SET search_path = ops;
        ALTER ROLE mcp_readonly SET statement_timeout = '10s';
        ALTER ROLE mcp_readonly SET idle_in_transaction_session_timeout = '30s';
        ```
7.  **[`docker/litellm/litellm_config.yaml`](../../docker/litellm/litellm_config.yaml) (`[Create]`)**: 섹션 2의 YAML 골격을 그대로 구현합니다.

#### B. 데이터베이스 마이그레이션

8.  **`migrations/001_init.sql` (`[Refactor]`, v4.1에서 Alembic 이관 후 삭제)**
    *   `ops.*`: 기존 `migrations/001_init.sql`의 `employees`, `board_posts`, `policy_docs`(`uq_policy_docs_active` 유지), `chat_audit_logs`, 활성 VIEW 3종(`ops.v_active_board_posts`, `ops.v_active_policies`, `ops.v_employee_ops_profile`)을 `ops.` 스키마로 이관합니다.
    *   `ops.domain_outbox`: `id BIGSERIAL PRIMARY KEY`, `event_id UUID UNIQUE NOT NULL`(앱 `uuid4()` 채번), `source_type VARCHAR(20) NOT NULL CHECK (source_type IN ('BOARD_POST', 'POLICY_DOC'))`, `source_key VARCHAR(64) NOT NULL`, `source_record_id BIGINT NOT NULL`, `source_version INT NOT NULL`, `op_type VARCHAR(16) NOT NULL CHECK (op_type IN ('UPSERT', 'DELETE'))`, `routing_key VARCHAR(64) NOT NULL`, `trace_id VARCHAR(64) NOT NULL`, `payload_json JSONB NULL`, `content_hash VARCHAR(64) NULL`, `status VARCHAR(20) NOT NULL DEFAULT 'PENDING' CHECK (status IN ('PENDING', 'PUBLISHING', 'PUBLISHED', 'DEAD_LETTER'))`, `retry_count INT NOT NULL DEFAULT 0`, `max_retries INT NOT NULL DEFAULT 5`, `lock_token UUID NULL`, `locked_at TIMESTAMPTZ NULL`, `next_retry_at TIMESTAMPTZ NOT NULL DEFAULT NOW()`, `published_at TIMESTAMPTZ NULL`, `last_error TEXT NULL`, `created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()`. Partial Index `idx_domain_outbox_pending ON ops.domain_outbox (next_retry_at, id) WHERE status IN ('PENDING', 'PUBLISHING')`.
    *   `knowledge.source_sync_state`: `source_type VARCHAR(20) NOT NULL`, `source_key VARCHAR(64) NOT NULL`, `last_source_version INT NOT NULL CHECK (last_source_version >= 0)`(최초 실패 시 센티넬 `0`, `SYNCED` 커밋 시에만 전진), `last_op_rank SMALLINT NOT NULL CHECK (last_op_rank IN (0, 1))`, `last_content_hash VARCHAR(64) NULL`, `last_event_id UUID NOT NULL`, `last_status VARCHAR(20) NOT NULL CHECK (last_status IN ('SYNCED', 'FAILED', 'DEAD_LETTER'))`, `last_error_code VARCHAR(64) NULL`, `retry_count INT NOT NULL DEFAULT 0`, `updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()`, `PRIMARY KEY (source_type, source_key)`. Index `idx_source_sync_state_updated ON knowledge.source_sync_state (updated_at DESC)`.
    *   `knowledge.rag_chunks`: 기존 `source_id`를 `source_key VARCHAR(64) NOT NULL` + `source_record_id BIGINT NOT NULL`로 교체하고 기존 `tsv_content TSVECTOR GENERATED ALWAYS AS (to_tsvector('simple', tokenized_content)) STORED` 생성 컬럼을 그대로 유지, `embedding extensions.vector(1024) NOT NULL`, `UNIQUE (source_type, source_key, source_version, chunk_index)`, Partial Index 3종(`USING hnsw (embedding extensions.vector_cosine_ops) WITH (m = 16, ef_construction = 64) WHERE is_active = TRUE`, `USING gin (tsv_content) WHERE is_active = TRUE`, `USING gin (LOWER(content) extensions.gin_bigm_ops) WHERE is_active = TRUE`).
    *   권한: `GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA ops TO ops_api_rw;`, `GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA ops TO ops_api_rw;`, `GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA knowledge TO knowledge_rw;`, `GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA knowledge TO knowledge_rw;`, `REVOKE ALL ON ALL TABLES IN SCHEMA ops FROM mcp_readonly;`, `GRANT SELECT ON ops.v_active_board_posts, ops.v_active_policies, ops.v_employee_ops_profile TO mcp_readonly;`.
9.  **[`migrations/__init__.py`](../../migrations/__init__.py) (`[Create]`)** & **[`migrations/runner.py`](../../migrations/runner.py) (`[Refactor]`)**
    *   기존 `from app.core.config import get_settings` 제거; `MIGRATION_DB_DSN`을 환경변수(`.env` 포함)에서 직접 로드합니다.
    *   `SET statement_timeout = 0;` → `SET search_path TO ops, knowledge, extensions;` → `SELECT pg_advisory_lock(hashtext('ai_agent_ops_flow:migrations'));` → `ops.schema_migrations` 확인·미적용 `*.sql` 적용 → 별도 `autocommit=True, row_factory=dict_row, prepare_threshold=None` 커넥션(`SET statement_timeout = 0; SET search_path TO ops;`)에서 `AsyncPostgresSaver.setup()`과 `AsyncPostgresStore.setup()`을 매 실행마다 멱등 호출 → 사후 권한 재적용(`ops_api_rw` `ALL TABLES/SEQUENCES IN SCHEMA ops`, `knowledge_rw` `ALL TABLES/SEQUENCES IN SCHEMA knowledge`, `mcp_readonly` `USAGE ON SCHEMA ops` + `REVOKE ALL ON ALL TABLES IN SCHEMA ops` + VIEW 3종 `GRANT SELECT`) → `pg_advisory_unlock`.

#### C. 공유 패키지 `app/shared/` (및 루트 패키지 유지)

10. **[`app/__init__.py`](../../app/__init__.py) (`[Keep]`)**, **[`app/shared/__init__.py`](../../app/shared/__init__.py) (`[Create]`)**: 금지 모듈(`kiwipiepy`, `aio_pika`, `sentence_transformers`, `optimum`, `onnxruntime`, `torch`) top-level import 금지.
11. **[`app/shared/config.py`](../../app/shared/config.py) (`[Create]`)**: `BaseServiceSettings`(`app_env`, `log_level`, `service_name`, `is_production`).
12. **[`app/shared/logging.py`](../../app/shared/logging.py) (`[Create]`)**: 4개 `app/` 서비스 공통 JSON 구조화 로거(`timestamp`, `level`, `service`, `trace_id`, `thread_id`, `event`, `latency_ms`), `trace_id_var`/`thread_id_var` `ContextVar`, `httpx` `X-Trace-Id` 요청 훅.
13. **[`app/shared/database.py`](../../app/shared/database.py) (`[Create]`)**: PgBouncer 무분기 풀 팩토리(`create_ops_pool`, `create_langgraph_pool`, `create_knowledge_pool` — `create_mcp_pool` 미포함). 모든 풀에서 `options` 제거 및 `prepare_threshold=None` 고정(`psycopg 3` prepared statement 완전 비활성화); `register_vector_async`는 `create_knowledge_pool` 내부에만 등록; `check_db_health`는 `tuple_row`와 `dict_row` 양쪽 응답 모두 안전하게 처리(`KeyError: 0` 방지).
14. **[`app/shared/content.py`](../../app/shared/content.py) (`[Create]`)**: 기존 `app/rag/chunker.py`에서 `normalize_content`, `compute_content_hash`, `format_board_post_content`를 추출해 `app/ops/`, `app/knowledge/`, `scripts/seed_data.py`가 공통 재사용합니다.
15. **[`app/shared/events.py`](../../app/shared/events.py) (`[Create]`)**: `KnowledgeSyncEvent`, `ROUTING_KEY_UPSERT = "ops.knowledge.upsert"`, `ROUTING_KEY_DELETE = "ops.knowledge.delete"`, `MAX_EVENT_PAYLOAD_BYTES = 204_800` (`200KiB`), `EventPayloadTooLargeError`, `serialize_event_checked()`(`json.dumps(event.model_dump(mode="json"), ensure_ascii=False).encode("utf-8")` 바이트 검증).
16. **[`app/shared/ml_client.py`](../../app/shared/ml_client.py) (`[Create]`)**: `EMBEDDING_DIMENSION = 1024`, `MLServiceUnavailableError`, `RerankerProtocol`, `LiteLLMEmbeddings(Embeddings)`(배치 크기 `embed_batch_size=16`, 빈 입력 `[]` 즉시 `[]` 반환, 동기 ABC 메서드 `embed_documents`/`embed_query` 및 비동기 `aembed_documents`/`aembed_query`, connect `2s`/단건 `4s` 또는 배치 `30s`, 요청 JSON에 `num_retries: 0` 병행, 1024차원·유한성 검증), `LiteLLMReranker`(`/v1/rerank`, connect `2s`/read `8s`, 요청 JSON `num_retries: 0`, Cohere `results[].index`·`results[].relevance_score` 원순서 역매핑 및 `[0.0, 1.0]` 유한성 검증, 위반/5xx/타임아웃 시 `MLServiceUnavailableError` 발생).
17. **[`app/shared/broker/__init__.py`](../../app/shared/broker/__init__.py) (`[Create]`)**, **[`app/shared/broker/protocol.py`](../../app/shared/broker/protocol.py) (`[Create]`)**:
    *   `DeliveryContext(queue_name: str, retry_count: int, max_retries: int = 4)` 데이터클래스 정의(`will_dead_letter = retry_count >= max_retries`).
    *   `EventPublisher` Protocol: `async def connect() -> None`, `async def publish(event: KnowledgeSyncEvent) -> None`, `async def close() -> None`.
    *   `EventConsumer` Protocol: `async def start(queue_name: str, handler: Callable[[KnowledgeSyncEvent, DeliveryContext], Awaitable[None]], *, prefetch_count: int) -> None`, `async def stop() -> None`.
    *   분기 예외 타입: `RetryableConsumerError(error_code: str, message: str)`(`x-retry-count` `0..3` → 재시도 큐, `>= 4` → `rag.index.dlq`), `NonRetryableConsumerError(error_code: str, message: str)`(즉시 `rag.index.dlq`), `RequeueMessageError`(종료 드레인 중 배치 경계 중단 시 재시도 카운트 소모 없이 `nack(requeue=True)` 복귀).
18. **[`app/shared/broker/rabbitmq.py`](../../app/shared/broker/rabbitmq.py) (`[Create]`)**: `aio-pika` 지연 import 어댑터. 선언 순서: `ops.knowledge.events`(topic) → **`rag.index.dlq` 선선언** → `rag.index.upsert`/`rag.index.delete`(Quorum + `x-delivery-limit: 5` + `x-dead-letter-exchange: ""` + `x-dead-letter-routing-key: "rag.index.dlq"` + `x-dead-letter-strategy: "at-least-once"` + `x-overflow: "reject-publish"`) → `rag.index.upsert.retry`(TTL `30000ms`)/`rag.index.delete.retry`(TTL `10000ms`)(Quorum + DLX `""` 메인 큐 + `x-dead-letter-strategy: "at-least-once"` + `x-overflow: "reject-publish"`). 각 `RabbitMQEventConsumer` 인스턴스는 독립 AMQP TCP 커넥션·채널을 생성해 `channel.set_qos(prefetch_count=prefetch_count)`를 적용하고, 발행·이관 시 `대상 큐 Publisher Confirm 완료 → 원본 ACK`를 강제하며 재시도/DLQ 이관 헤더에 `"x-error-code"`를 추가합니다. `RequeueMessageError` 수신 시 `message.nack(requeue=True)`로 즉시 복귀합니다.

#### D. Ops API 패키지 `app/ops/` (및 기존 `app/` 레거시 파일 삭제)

19. **[`app/ops/__init__.py`](../../app/ops/__init__.py)**, **[`app/ops/domain/__init__.py`](../../app/ops/domain/__init__.py)**, **[`app/ops/agent/__init__.py`](../../app/ops/agent/__init__.py)**, **[`app/ops/api/__init__.py`](../../app/ops/api/__init__.py)**, **[`app/ops/api/v1/__init__.py`](../../app/ops/api/v1/__init__.py)** (`[Create]`): 하위 패키지 초기화.
20. **[`app/ops/config.py`](../../app/ops/config.py) (`[Create]`)**: `OpsSettings(BaseServiceSettings)` — 섹션 2 환경변수 표의 `api` 소유 전체 필드 명시(`max_iterations=3`, `mcp_enabled=False` [오프라인 단위·통합 테스트 격리용 코드 기본값; Compose/`.env.example` 기본 `true`], `mcp_server_url`, `mcp_api_token`, `langfuse_public_key`, `langfuse_secret_key`, `langfuse_base_url` 등, 와일드카드 미사용).
21. **[`app/ops/errors.py`](../../app/ops/errors.py) (`[Create]`)**: `ApiError(status_code, code, detail, headers)` 및 FastAPI 전역 예외 핸들러(`ApiError`, `HTTPException`, `RequestValidationError`, `EventPayloadTooLargeError → 413`, `ThreadLockUnavailableError → 503`, `PoolTimeout → 503 Retry-After: 5`) 등록으로 모든 HTTP 오류 바디를 `{"code": str, "detail": str}`로 통일합니다.
22. **[`app/ops/server.py`](../../app/ops/server.py) (`[Create]`)**: `python -m app.ops.server` PID 1 엔트리포인트. `uvicorn.Config`에 `timeout_lame_duck=settings.lame_duck_timeout_sec`(`5s`)과 `timeout_graceful_shutdown=settings.sse_drain_timeout_sec + 5`(`60s`)를 지정하고, `handle_exit` 오버라이드에서 `app.state.is_draining = True` 설정 후 실행 중 이벤트 루프에 `loop.call_soon_threadsafe(app.state.drain_event.set)`으로 안전하게 통지합니다.
23. **[`app/ops/main.py`](../../app/ops/main.py) (`[Create]`)**: `create_app()`에서 `TraceAndMetricsMiddleware`(`X-Trace-Id`가 유효 W3C 32-hex이면 소문자 정규화, 비-32-hex는 비채팅 엔드포인트에서 보존, 미제공 시 `uuid4().hex` 생성 → `trace_id_var` 설정), `ops_pool`, `langgraph_pool`, `RedisThreadLock`, `ModelRouter`, `ObservabilityManager`, `RetrievalClient`, `McpClient`, `AsyncPostgresSaver`, `AsyncPostgresStore`(`open_db_pool=False` 단위 테스트 모드에서는 `MemorySaver()`·`InMemoryStore()` 폴백), `MetricsRegistry`를 초기화합니다. `lifespan`에서 단일 드레인 감시 태스크(`await drain_event.wait()` → `await asyncio.sleep(settings.sse_drain_timeout_sec)` → `sse_cancel_event.set()`)를 관리하며, 종료 시 `BG Profile 10s → langfuse.flush() → httpx/DB/Redis 종료`를 실행합니다. 기동 시 `APP_ENV=production`이면 `DEFAULT_USER_ID` 폴백 및 기본 개발 시크릿(`ADMIN_API_KEY`, `INTERNAL_API_TOKEN`, `MCP_API_TOKEN`, `LITELLM_MASTER_KEY` 공백 또는 `dev-` 접두사)을 `RuntimeError`로 차단합니다. `GET /`는 `STATIC_INDEX_PATH = Path(__file__).resolve().parents[1] / "static" / "index.html"`을 서빙하며, `GET /health`(순수 liveness `200`), `GET /ready`(`ops` DB + `not is_draining`; `Redis`·`Infinity` 검사 제외)를 제공합니다.
24. **[`app/ops/auth.py`](../../app/ops/auth.py) (`[Create]`)**: 기존 `app/core/auth.py` 이관(`validate_auth_settings` — `APP_ENV=production` 시 `dev-`/공백 시크릿 검증 포함, `get_current_user`, `require_admin_key`, `ApiError` 적용).
25. **[`app/ops/locks.py`](../../app/ops/locks.py) (`[Create]`)**: `LockLease`, `ThreadLockUnavailableError`, `ThreadLock` Protocol(`async def try_acquire/renew/release/is_locked/aclose`, `def acquire(thread_id) -> AbstractAsyncContextManager[LockLease]`), `RedisThreadLock`(Redis 키 형식 `lock:thread:{thread_id}`, Lua CAS, `socket_connect_timeout=2.0`, `socket_timeout=2.0`, 10s 하트비트, CAS `0`/연속 2회 실패/`now >= lease_deadline - 5.0` 취소 트리거), 테스트용 `InMemoryThreadLock`.
26. **[`app/ops/llm.py`](../../app/ops/llm.py) (`[Create]`)**: `LLMConfigurationError`(`LITELLM_LLM_BASE_URL` 또는 `LITELLM_MASTER_KEY` 공백 시 발생), `LiteLLMChatOpenAI(ChatOpenAI)`(`_agenerate`/`_astream` 호출별 관리 가변 슬롯 `ContextVar`를 스코핑해 응답 훅이 캡처한 모델명 헤더를 `response_metadata["litellm_model_name"]`에 각인 후 `finally`에서 원복 — `ainvoke`/`with_structured_output`/LangGraph 자식 태스크 및 병렬 호출 전 경로 호환), `ModelRouter`(`get_fast_model()`, `get_main_model()`, 범용 `get_model(alias: str)` 제공; `LiteLLMChatOpenAI(base_url=settings.litellm_llm_base_url, api_key=settings.litellm_master_key, model=alias, max_retries=0, stream_usage=True, require_finish_signal=True, timeout=45.0, http_async_client=shared_client)`). 별도 `model_kwargs` `extra_body` 미사용; 공유 `httpx.AsyncClient`의 `request` 훅에서 `X-Trace-Id` 주입 및 헤더 초기화, `response` 훅에서 4종 모델명 응답 헤더 우선순위(`x-litellm-model-name`, `x-litellm-model`, `x-litellm-response-model`, `x-litellm-call-model`; `x-litellm-model-id` 해시 제외) 캡처, `lifespan` 종료 시 `aclose()` 호출.
27. **[`app/ops/observability.py`](../../app/ops/observability.py) (`[Create]`)**: `LiteLLMAwareCallbackHandler(CallbackHandler)`가 `on_llm_end`에서 `super().on_llm_end()` **호출 직전** `if response.llm_output is None: response.llm_output = {}` 초기화 후, (1순위) `consume_litellm_model_header()` → (2순위) `LiteLLMChatOpenAI`가 각인한 `response_metadata["litellm_model_name"]` → (3순위) `response_metadata["model_name"]` → `llm_output["model_name"]` 순으로 추출해 벤더 접두사(`gemini/`, `openai/`, `anthropic/`)를 정규화하여 `response.llm_output["model_name"]`에 선주입합니다. Phase 5 fail-open `@observe()` 계측 헬퍼 `observe_operation()`, `update_current_observation()`, 중첩 RAG Span 중복 방지 `rag_observation_scope()`를 제공해 5개 커스텀 Span(`intent_router`, `hybrid_rag_search`, `mcp_read_tool`, `mcp_write_tool`, `mcp_client_call`)을 단일 `trace_id` 트리에 연결합니다.
28. **[`app/ops/metrics.py`](../../app/ops/metrics.py) (`[Create]`)**: `prometheus-client` 기반 레지스트리(`api_active_sse_connections` Gauge, `api_http_requests_total` Counter — `path` 라벨은 반드시 FastAPI 라우트 템플릿 `request.scope["route"].path` 또는 미매칭 시 `"__unmatched__"`로 정규화, `api_rag_unavailable_total` Counter, `api_db_pool_exhausted_total` Counter, `api_lock_lost_total` Counter, `api_lock_backend_unavailable_total` Counter).
29. **[`app/ops/retrieval_client.py`](../../app/ops/retrieval_client.py) (`[Create]`)**: `retrieval-service:8002` HTTP 클라이언트(connect `2s`, read `16s`, `INTERNAL_API_TOKEN` Bearer, `X-Trace-Id` 전파, `POST /v1/search` [`hybrid_rag_search` 단독 호출 Span 계측 포함], `GET /v1/sync-status`, 실패 시 `RetrievalServiceUnavailableError`).
30. **[`app/ops/mcp_client.py`](../../app/ops/mcp_client.py) (`[Create]`)**: `MultiServerMCPClient`의 서버별 `StreamableHttpConnection` dict 내부에 `httpx_client_factory`와 `timeout`/`sse_read_timeout`을 배치하고, 팩토리 내부에서 `httpx.Timeout(connect=2.0, read=10.0, write=10.0, pool=5.0)`과 `X-Trace-Id` 요청 훅·`MCP_API_TOKEN` Bearer를 강제합니다. 도구 지연 탐색(lazy discovery) 및 장애 시 `retry_cooldown_sec = 5.0` 재시도 쿨다운을 적용하며, 호출 경계에서 `mcp_client_call` Span 계측 및 `httpx.ConnectError`·`httpx.TimeoutException` 등 Transport/Session 예외를 구조화 오류로 변환합니다.
31. **[`app/ops/domain/schemas.py`](../../app/ops/domain/schemas.py) (`[Create]`)**: 기존 `app/domain/schemas.py` 이관 및 확장. `PostCreateRequest.content`/`PostUpdateRequest.content`/`PolicyCreateRequest.content_md`의 문자 수 `max_length`를 `204800` 이상으로 상향(또는 제거)해 `200KiB` UTF-8 검증이 `422`가 아닌 `serialize_event_checked()` → `413`으로 도달하도록 보장합니다. `HealthResponse`, `ReadyResponse`, `ErrorEventPayload(code, message, retryable, partial)`, `RagSyncStatusResponse`(BFF 집계), `ChatResumeRequest`, `ChatHistoryItem`, `MemoryProfileResponse` 정의.
32. **[`app/ops/domain/repository.py`](../../app/ops/domain/repository.py) (`[Create]`)**: `rag_chunks` 직접 접근 제거. `create_post`, `update_post`, `delete_post`(`RETURNING id, version`), `create_or_revise_policy`(`COALESCE(MAX(version), 0) + 1` 채번), `delete_policy`(`RETURNING id, version`) 모두 동일 `ops` 트랜잭션 안에서 `ops.domain_outbox`에 적재합니다(`BOARD_POST` `UPSERT`의 `payload.body`는 원문 `board_posts.content`만 담고 `content_hash`는 `format_board_post_content(title, department, category, content)` 기준으로 산출; `UPSERT`는 `serialize_event_checked()` 통과 `payload` + `routing_key="ops.knowledge.upsert"`, `DELETE`는 `payload_json=NULL` + `content_hash=NULL` + `routing_key="ops.knowledge.delete"`, 공통 `trace_id` 기록). `get_ops_outbox_summary()`와 `ops.chat_audit_logs` 동기 기록·조회 포함.
33. **`app/ops/agent/` (`[Create]`)**:
    *   [`state.py`](../../app/ops/agent/state.py): v4.0 `AgentState`/`AgentContext` 정의([architecture.md](../architecture.md#44-langgraph-상태-머신-장기-기억-및-state-압축)).
    *   [`prompts.py`](../../app/ops/agent/prompts.py): 라우터(`RouteDecision`), `현재 시각(KST)` 및 `RAG_SERVICE_UNAVAILABLE` 즉시 안내 지침 포함 Ops 시스템 프롬프트(`build_ops_system_prompt`), 기존 `running_summary`·`profile_memories`를 선택 주입하는 Fast-Path 프롬프트(`build_simple_system_prompt`), CJK/비-CJK 휴리스틱 `estimate_token_count()` 및 이진 탐색 `truncate_summary_to_token_cap()`, 요약·프로필 추출 프롬프트.
    *   [`tools.py`](../../app/ops/agent/tools.py): `search_workspace_knowledge`(`RetrievalClient` 호출 + `hybrid_rag_search` Span, `RetrievalServiceUnavailableError` 시 `RAG_SERVICE_UNAVAILABLE` 반환), `mcp_client` 래퍼(`get_employee_profile` 사번 서버 강제 주입; `send_team_webhook`의 `channel_key`는 `POL-SECURITY` 제3조 1항 및 프롬프트 인젝션 방어를 위해 `Literal["general_affairs", "ops_alert"]`로 스키마 고정).
    *   [`memory.py`](../../app/ops/agent/memory.py): `AsyncPostgresStore` KV 조회/삭제 및 `Background Profile Extractor`(`HumanMessage` 원문 한정, `_encode_namespace_label` 양방향 이스케이프[`%`, `.`, `\x00`]로 `("profile", encoded_user_id)` 네임스페이스 안전화, `MAX_PROFILE_SLOTS = 20` / `MAX_PROFILE_VALUE_CHARS = 200` 상한 강제, 네이티브 `store.aput(..., index=False)` 직접 호출 — `pg_advisory_xact_lock` 미사용, `app.state.bg_tasks` 10s 드레인 연동).
    *   `nodes.py` *(v4.1에서 [`app/ops/agent/nodes/`](../../app/ops/agent/nodes/__init__.py) 패키지로 분할)* & [`graph.py`](../../app/ops/agent/graph.py): 전체 `StateGraph`(`build_ops_graph`) 구현(Phase 1 임시 `stub_ops_answer`/`build_phase1_graph` 스캐폴딩은 제거 완료). `intent_router`·`mcp_read_tool`·`mcp_write_tool` `@observe()` 계측, `extract_streamable_text` 차단 목록에 `reasoning_content`·`redacted_thinking` 포함, 상태 압축 히스테리시스(`PRUNE_TRIGGER_MESSAGES = 6`, `PRUNE_KEEP_MESSAGES = 4`, `MIN_PRUNE_MESSAGES = 2`), `execute_write_tool`의 `approval_id` 및 `X-Idempotency-Key`는 `f"{thread_id}:{hashlib.sha256(tool_call['id'].encode('utf-8')).hexdigest()[:16]}"`로 결정적 생성.
34. **[`app/ops/api/v1/chat.py`](../../app/ops/api/v1/chat.py) (`[Create]`)**: `is_draining` 시 즉시 `503 (code="server_draining")`, `_resolve_chat_trace_id()`로 `/chat/stream`·`/chat/resume` 진입 시 비-32-hex 요청 `X-Trace-Id`를 W3C 32-hex로 일관 정규화하고 Langfuse 루트 Span(`metadata={"version": "v4.0"}`)에 연결, IDOR 소유권 검증(분산 락 획득 전 체크포인트 `metadata["user_id"]` / `ops.chat_audit_logs.user_id` 확인: 타인 소유 시 `403`, `/history` 미존재 시 `404`, `/stream` 미존재 시 신규 스레드 생성), `RedisThreadLock` 단일 소유자(`_LockReleasingStreamingResponse` + `asyncio.shield` + `released` 플래그), `ThreadLockUnavailableError → 503`, `event_generator()` 내부에서 `graph.astream()`을 **자식 `asyncio.Task` + 유계 큐로 격리 실행**해 `lock_lost_event` 또는 `sse_cancel_event`(55s) 발화 시 자식 태스크만 취소·정리하고 `event: error (code="lock_lost" | "server_shutdown")`를 안전하게 송출, `LLMConfigurationError → event: error (code="configuration_error", retryable=false, partial=false)`, `api_active_sse_connections` Gauge 증감, 테스트/런타임 오버라이드 훅(`app.state.{compression_enabled,lock_heartbeat_interval_sec,lock_safety_margin_sec}`), `POST /api/v1/chat/resume`, `GET /api/v1/chat/history/{thread_id}`.
35. **[`app/ops/api/v1/posts.py`](../../app/ops/api/v1/posts.py) (`[Create]`)**, **[`app/ops/api/v1/policies.py`](../../app/ops/api/v1/policies.py) (`[Create]`)**: `app.state.ops_pool` 사용, 인프로세스 `_notify_outbox` 제거, `EventPayloadTooLargeError → 413`, `PoolTimeout → 503 (db_pool_exhausted)`.
36. **[`app/ops/api/v1/rag.py`](../../app/ops/api/v1/rag.py) (`[Create]`)**: BFF `GET /api/v1/rag/sync-status`(`limit: int = 20`, `1..100` 전달; `ops.domain_outbox` 집계 + `RetrievalClient.get_sync_status()` 병합, 후자 실패 시 `knowledge_status="unavailable"`).
37. **[`app/ops/api/v1/memory.py`](../../app/ops/api/v1/memory.py) (`[Create]`)**: `GET /api/v1/memory/{user_id}`, `DELETE /api/v1/memory/{user_id}`(본인 소유권 `403`).
38. **[`app/ops/api/v1/metrics.py`](../../app/ops/api/v1/metrics.py) (`[Create]`)**: `GET /metrics`(`prometheus_client.generate_latest`, `CONTENT_TYPE_LATEST`).
39. **[`app/static/index.html`](../../app/static/index.html) (`[Refactor]`)**: 상단 배지 `v4.0 Ops Console`, `checkHealth()` `/ready` 연동, BFF `sync-status` 배지(`outbox_pending`, `knowledge_status`, `worker_counts.synced/failed/dead_letter` 렌더링), `409`/`503`·`retryable: true` 시 입력창 복원, HITL 승인/거절 패널 및 `!response.ok` 전 HTTP 오류·네트워크 오류·SSE `event: error` 시 버튼 재활성화를 반영합니다.
40. **기존 `app/` 레거시 삭제 (`[Delete]`, 완료)**: `app/main.py`, `app/core/{__init__,auth,config,database,llm,locks,observability}.py`, `app/domain/{__init__,repository,schemas}.py`, `app/agent/{__init__,graph}.py`, `app/api/{__init__,v1/__init__,v1/chat,v1/policies,v1/posts,v1/rag}.py`.

#### E. Outbox Relay 패키지 `app/relay/`

41. **[`app/relay/__init__.py`](../../app/relay/__init__.py) (`[Create]`)**, **[`app/relay/config.py`](../../app/relay/config.py) (`[Create]`)**: `RelaySettings(BaseServiceSettings)`(`ops_db_dsn`, `rabbitmq_url`, `poll_interval_sec=0.5`, `batch_size=20`, `lease_timeout_sec=60`, `backoff_min_sec=1.0`, `backoff_max_sec=15.0`, `heartbeat_path="/tmp/relay.heartbeat"`).
42. **[`app/relay/worker.py`](../../app/relay/worker.py) (`[Create]`)**: 기존 `app/rag/outbox_worker.py`의 검증된 2단계 클레임·만료 리스 회수(`retry_count + 1 >= max_retries → DEAD_LETTER`)·`_release_unstarted_jobs`·지수 백오프 `PENDING` 복구 로직을 이식합니다. `EventPublisher.publish()` 성공 시 `status='PUBLISHED', published_at=NOW(), payload_json=NULL` 갱신; `EventPayloadTooLargeError` 시 즉시 `DEAD_LETTER`; `SIGTERM` 드레인 중 미시작 클레임 행 즉시 `PENDING` 반납.
43. **[`app/relay/main.py`](../../app/relay/main.py) (`[Create]`)**: `python -m app.relay.main` 엔트리포인트. 기동 시 heartbeat 생성 전 유계 RabbitMQ 연결 재시도 루프(`1s..5s` 백오프), `SIGTERM` 내부 드레인 예산 `drain_timeout_sec=13.0`(Compose `stop_grace_period: 15s` 대비 `2s` 정리 여유 마진), heartbeat 파일 갱신.

#### F. Knowledge 패키지 `app/knowledge/` (`worker/` · `api/` 서브패키지 분리 및 기존 `app/rag/` 삭제)

44. **[`app/knowledge/__init__.py`](../../app/knowledge/__init__.py) (`[Create]`)**, **[`app/knowledge/config.py`](../../app/knowledge/config.py) (`[Create]`)**:
    *   `KnowledgeWorkerSettings(BaseServiceSettings)`: `knowledge_db_dsn`, `litellm_ml_base_url`, `litellm_master_key`, `embed_alias`, `embed_max_concurrency=1`, `embed_batch_size=16`, `max_chunk_chars=500`, `chunk_overlap=80`, `rabbitmq_url`, `heartbeat_path="/tmp/worker.heartbeat"`.
    *   `RetrievalSettings(BaseServiceSettings)`: `knowledge_db_dsn`, `litellm_ml_base_url`, `litellm_master_key`, `embed_alias`, `rerank_alias`, `vector_score_threshold=0.35`, `rrf_k=60`, `channel_limit=20`, `rerank_top_k=12`, `rerank_score_threshold=0.35`, `internal_api_token`, `allow_eval_search_mode=False`.
45. **[`app/knowledge/chunker.py`](../../app/knowledge/chunker.py) (`[Create]`)**: 기존 `app/rag/chunker.py` 이관(`app/shared/content.py` 재사용, 청크별 `TextChunk.content_hash = compute_content_hash(piece)` 산출).
46. **[`app/knowledge/tokenizer.py`](../../app/knowledge/tokenizer.py) (`[Create]`)**: 기존 `app/rag/tokenizer.py` 이관 및 `get_kiwi()`를 **`Kiwi(model_type="cong", num_workers=1)`**로 고정(`kiwipiepy==0.26.0` 호환).
47. **[`app/knowledge/worker/__init__.py`](../../app/knowledge/worker/__init__.py) (`[Create]`)**, **[`app/knowledge/worker/indexer.py`](../../app/knowledge/worker/indexer.py) (`[Create]`)**, **[`app/knowledge/worker/main.py`](../../app/knowledge/worker/main.py) (`[Create]`)**:
    *   `indexer.py`: `handler(event: KnowledgeSyncEvent, ctx: DeliveryContext)` 시그니처를 구현합니다. `UPSERT` 소비자는 임베딩 전 `knowledge.source_sync_state` 경량 선조회로 이미 적용된 구버전·중복(`(event.source_version, event.op_rank) <= (last_source_version, last_op_rank)`)만 단락 처리합니다(`BOARD_POST` 청킹 입력은 `format_board_post_content(title, department, category, body)` 적용). `chunk_document`와 `tokenize_for_index`는 전용 `ThreadPoolExecutor(max_workers=1)`로 오프로드해 이벤트 루프를 보호하고, `asyncio.Semaphore(embed_max_concurrency)` + `EMBED_BATCH_SIZE=16` 마이크로 배치 임베딩(배치 경계마다 종료 이벤트 확인, 중단 시 `RequeueMessageError` → `nack(requeue=True)`) 후 짧은 최종 쓰기 트랜잭션에서 `pg_advisory_xact_lock` + `source_sync_state FOR UPDATE` → `(source_version, op_rank)` 비교 → Atomic Swap(`knowledge.rag_chunks.content_hash`에는 청크별 `chunk.content_hash` 저장) → `source_sync_state`(`last_content_hash`에는 문서 단위 `doc_hash`, `last_status='SYNCED'`, `last_error_code=NULL`, 워터마크 전진) 갱신을 수행합니다. `DELETE` 소비자는 ML 호출 없이 동일 직렬화·단조 비교 후 `is_active=FALSE` 처리와 함께 `knowledge.source_sync_state`(`last_op_rank=1`, `last_content_hash=NULL`, 미존재 시 tombstone `INSERT`, `last_status='SYNCED'`)를 갱신하고 커밋 후 `ACK`합니다. 중복·구버전 이벤트는 기존 상태를 덮어쓰지 않고 구조화 로그 기록 후 no-op `ACK`하며, 실패 시에는 `FOR UPDATE` 내에서 `(event.source_version, event.op_rank) > (last_source_version, last_op_rank)`일 때만 워터마크를 전진시키지 않은 채(최초 실패 시 센티넬 `last_source_version=0, last_op_rank=0, last_content_hash=NULL` `INSERT`) `last_status = 'DEAD_LETTER' if (ctx.will_dead_letter or non_retryable) else 'FAILED'`, `last_error_code`, `retry_count = ctx.retry_count + 1`만 갱신합니다.
    *   `main.py`: `python -m app.knowledge.worker.main` 엔트리포인트. `rag.index.upsert`(`prefetch_count=1`)와 `rag.index.delete`(`prefetch_count=8`)에 독립 `RabbitMQEventConsumer` 인스턴스(독립 AMQP TCP 커넥션·채널) 2개를 순차 기동(기동 시 `1s..5s` 연결 재시도 루프 포함, Quorum 큐 선언 경합 방지 및 TCP 백프레셔 격리)하고, 유휴 상태에서도 헬스체크가 유지되도록 10s 주기 heartbeat 갱신 태스크와 `SIGTERM` 내부 드레인(`25.0s`, Compose `stop_grace_period: 30s` 대비 `5s` 정리 여유 마진)을 수행합니다.
48. **[`app/knowledge/api/__init__.py`](../../app/knowledge/api/__init__.py) (`[Create]`)**, **[`app/knowledge/api/retriever.py`](../../app/knowledge/api/retriever.py) (`[Create]`)**, **[`app/knowledge/api/sync_status.py`](../../app/knowledge/api/sync_status.py) (`[Create]`)**, **[`app/knowledge/api/main.py`](../../app/knowledge/api/main.py) (`[Create]`)**:
    *   `retriever.py`: 기존 `app/rag/retriever.py` 이관(`HybridRetriever` `Protocol` 및 `PostgresHybridRetriever`, `knowledge.rag_chunks` `source_key`/`source_record_id`, `build_hybrid_rrf_sql`/`build_lexical_rrf_sql`, `apply_rerank_cutoff`, `LiteLLMEmbeddings`, `LiteLLMReranker`, `SET LOCAL hnsw.iterative_scan = 'relaxed_order'`).
    *   `sync_status.py`: `knowledge.source_sync_state` 상태별 집계(`synced`, `failed`, `dead_letter`) 및 최근 기록(`LIMIT 20`, `last_error_code`만 반환) 조회.
    *   `main.py`: `uvicorn app.knowledge.api.main:app --host 0.0.0.0 --port 8002`. `create_retrieval_app(..., retriever: HybridRetriever | None = None)` Protocol DI 경계 제공, `X-Trace-Id` 요청 바인딩 미들웨어 등록, 기동 시 `APP_ENV=production`이고 `ALLOW_EVAL_SEARCH_MODE=true`이거나 `INTERNAL_API_TOKEN`/`LITELLM_MASTER_KEY`가 공백·`dev-` 접두사이면 `RuntimeError`로 fail-closed 차단. `INTERNAL_API_TOKEN` Bearer 의존성, `POST /v1/search`(`ALLOW_EVAL_SEARCH_MODE=false` 시 `mode != "hybrid_rerank"` → `403`, `MLServiceUnavailableError` → `503`), `GET /v1/sync-status`, `GET /health`, `GET /ready`(`knowledge` DB).
49. **기존 `app/rag/` 레거시 삭제 (`[Delete]`, 완료)**: `app/rag/ml_models.py`는 Phase 2-A 실측 게이트 통과 직후, 나머지 `app/rag/{__init__,chunker,tokenizer,retriever,outbox_worker}.py`는 Phase 2-B에서 모두 삭제 완료했습니다.

#### G. 독립 MCP 서버 `mcp_server/` (완전 독립 이미지)

50. **[`mcp_server/Dockerfile`](../../mcp_server/Dockerfile) (`[Create]`)**, **[`mcp_server/.dockerignore`](../../mcp_server/.dockerignore) (`[Create]`)**, **[`mcp_server/pyproject.toml`](../../mcp_server/pyproject.toml) (`[Create]`)**, **[`mcp_server/uv.lock`](../../mcp_server/uv.lock) (`[Create]`)**: 경량 Python 3.12 이미지(`WORKDIR /app`, `ENV PATH="/app/.venv/bin:$PATH" MALLOC_ARENA_MAX=2`, `COPY pyproject.toml uv.lock ./` → `uv sync --frozen --no-install-project --no-dev` → `COPY . ./mcp_server` → `CMD ["python", "-m", "mcp_server.server"]`), `fastmcp>=4.2.9`, `psycopg[binary,pool]>=3.3.4`, `httpx>=0.28`, `pydantic-settings>=2.7`(`pgvector`·`app/shared/` 비의존).
51. **[`mcp_server/__init__.py`](../../mcp_server/__init__.py) (`[Create]`)**, **[`mcp_server/server.py`](../../mcp_server/server.py) (`[Create]`)**: `from fastmcp.server.auth.providers.jwt import StaticTokenVerifier`; `mcp = FastMCP(name="ai-agent-ops-mcp", auth=StaticTokenVerifier(tokens={settings.mcp_api_token: {"client_id": "ops-api", "scopes": ["tools"]}}))`, `/health`는 `@mcp.custom_route("/health", methods=["GET"])`(인증 우회)로 등록하고 `mcp.run(transport="http", host=settings.mcp_host, port=settings.mcp_port, stateless_http=True)`로 기동합니다(`APP_ENV=production` 시 `MCP_API_TOKEN` 공백·`dev-` 접두사 차단; `send_team_webhook`의 `channel_key`는 `POL-SECURITY` 제3조 1항 기준 `Literal["general_affairs", "ops_alert"]` 고정 검증). 자체 `mcp_pool`(`prepare_threshold=None`, `options` 없음, `max_size=4`) 및 자체 JSON 구조화 로거(`X-Trace-Id` 전파) 내장.
52. **[`mcp_server/tools/__init__.py`](../../mcp_server/tools/__init__.py) (`[Create]`)**, **[`mcp_server/tools/rdb_tools.py`](../../mcp_server/tools/rdb_tools.py) (`[Create]`)**, **[`mcp_server/tools/external_tools.py`](../../mcp_server/tools/external_tools.py) (`[Create]`)**, **[`mcp_server/data/kr_holidays_2025_2027.json`](../../mcp_server/data/kr_holidays_2025_2027.json) (`[Create]`)**: 활성 VIEW 3종 전용 도구(`get_employee_profile`, `get_board_stats`, `list_active_policies`)와 공휴일(`Nager.Date` 3s + 로컬 JSON 폴백)·allowlist Webhook(`WEBHOOK_CHANNELS_JSON` URL 매핑 + 미설정/빈 문자열 시 Mock 기본값, `follow_redirects=False`, 5s, `X-Idempotency-Key`) 구현.

#### H. 데이터 · 스크립트 · 테스트 · 문서

53. **시드 데이터 (`[Keep]`: [`employees.json`](../../data/seed/employees.json), [`posts.json`](../../data/seed/posts.json), [`policies.json`](../../data/seed/policies.json), [`policy_expense.md`](../../data/seed/policy_expense.md), [`policy_leave.md`](../../data/seed/policy_leave.md), [`policy_security.md`](../../data/seed/policy_security.md))**, **[`data/eval_golden_set.json`](../../data/eval_golden_set.json) (`[Create]`)**: 시드 불변식([implementation-plan.md](../implementation-plan.md#5-시드-데이터-5-버킷-골든셋-및-3대-정량-벤치마크-계약)) 유지 및 5-버킷 20문항 골든셋 생성.
54. **[`scripts/__init__.py`](../../scripts/__init__.py) (`[Create]`)**, **[`scripts/prepare_infinity_onnx.py`](../../scripts/prepare_infinity_onnx.py) (`[Create]`)**: 기존 `app/rag/ml_models.py`의 INT8 양자화·노드명 패치 파이프라인을 추출해 (1) 격리 서브프로세스 자기 재호출(`-m scripts.prepare_infinity_onnx`) 및 `--mode`(`prepare`/`export-fp32`/`normalize-gemm`/`quantize-onnx`) 4모드 지원, (2) `quantize_dynamic(model_input, model_output=staging_dir / "model.onnx", use_external_data_format=True)` 직접 지정 + `QUANTIZED_CACHE_SCHEMA_VERSION = 3` 및 `.quantized_ready` 스키마 마커, (3) 사전 빌드 FP32 ONNX 고속 스테이징(`_stage_prebuilt_fp32_onnx`) 및 `jinaai/` 후보용 `_needs_trust_remote_code` 가드, (4) `bge-m3` `modules.json`/`1_Pooling/*`/`2_Normalize/*` 및 토크나이저/설정 JSON을 `./.cache/infinity_onnx/{bge-m3,bge-reranker-v2-m3}`에 복사 보존(`uv run --extra ml-prep python -m scripts.prepare_infinity_onnx --output-dir ./.cache/infinity_onnx`).
55. **[`scripts/gate_infinity_resources.py`](../../scripts/gate_infinity_resources.py) (`[Create]`)** & `scripts/gate_ml_resources.py` (`[Delete]`, Phase 2-A 통과 후 삭제 완료): 기존 `scripts/gate_ml_resources.py`의 `SCENARIO2_QUERY`(*"사내 규정 제4조 2항 경비 한도랑 방금 총무팀이 공지 게시판에 올린 12월 회식 예외 안내 알려줘."*), `BENCHMARK_CANDIDATES`(12건; `post:seed_dec_dinner:v1#c0`은 게이트 전용 합성 후보 ID이며 실제 DB `source_id` 포맷 `post:{id}:v{ver}#c{idx}`와 별개), `percentile()`을 재사용하며 `--mode phase2a`(단독 `infinity < 4.0GiB`, 워밍 `< 60s`, `p95 < 2.0s`, `[0.0, 1.0]` Sigmoid, Top-2: `policy:POL-EXPENSE:v1#c3`·`post:seed_dec_dinner:v1#c0`)와 `--mode full`(10컨테이너 합계 `< 6.5GiB` 포함), `--restart-infinity`, `--warmup-runs`, `--timed-runs`, 추론 중 백그라운드 `docker stats` 피크 메모리 샘플링을 지원합니다.
56. **[`scripts/smoke_litellm.py`](../../scripts/smoke_litellm.py) (`[Create]`)** & `scripts/smoke_gemini.py` (`[Delete]`, Phase 1 삭제 완료): 5단계 라이브 스모크 — (1) `ops-fast` `with_structured_output(RouteDecision)` 엄격 단언, (2) `ops-fast` 스트리밍·`reasoning_effort` 수락·`reasoning_content` 미노출, (3) `ops-main` 합성 2턴 도구 호출 `thought_signature` 유지, (4) `ops-main` 1턴 도구 호출 결과를 `ops-main-fallback` 2턴으로 핸드오프해 동일 벤더 패밀리 간 `thought_signature` 호환 검증, (5) `ops-fast-fallback-test` 결정적 Pre-Stream 폴백 및 LiteLLM `v1.113.5` `x-litellm-model-name` 응답 헤더 우선 귀속·Langfuse v5 실제 모델명 귀속 검증.
57. **[`scripts/seed_data.py`](../../scripts/seed_data.py) (`[Refactor]`)**: `from app.core.config import get_settings` 제거(`OPS_DB_DSN` 직접 로드), `app/shared/content.py` 및 `app/shared/events.py` 재사용(`sha256_text` 중복 제거), `ops.*` + `ops.domain_outbox` 멱등 적재. `--wait` 옵션(`--api-url http://localhost:8000`, `--timeout 60`)은 `expected_doc_count = len(policies) + len(posts)`(18건) 기준으로 `GET /api/v1/rag/sync-status`를 1s 간격 폴링해 `outbox_pending == 0 and outbox_publishing == 0 and knowledge_status == "ok" and worker_counts is not None and worker_counts["synced"] >= expected_doc_count` 시 성공 종료, `outbox_dead_letter > 0 or (worker_counts is not None and worker_counts["dead_letter"] > 0)` 시 즉시 실패 종료합니다.
58. **[`scripts/eval_benchmark.py`](../../scripts/eval_benchmark.py) (`[Create]`)**: `retrieval-service` HTTP 호출(`ALLOW_EVAL_SEARCH_MODE=true`), `ops.checkpoint_blobs` 용량 SQL, 상수·환경변수(`EVAL_MODEL_PRICING_JSON` 및 `DEFAULT_MODEL_PRICING_USD`) 단가표 기반 3대 정량 벤치마크 CLI. `SlidingWindowRpmPacer`(`--rpm-limit`, `--turn-delay-sec`), `--sections`, `--output-json`, `--json`, `--cleanup`, `--strict-latency-gate` 옵션을 제공하며, `run_compression_benchmark`는 압축 순수 효과 측정을 위해 `mcp_client=None`으로 `build_ops_graph`를 실행하고, 2-Tier 라우팅 게이트는 `all_simple_routed`·총 토큰·추정 비용을 필수 검증하되 지연(`ON < OFF`)은 이기종 모델 분리/`"unknown"` fail-closed/`--strict-latency-gate` 시에만 필수 강제하고 동일 주 모델 구성에서는 `informational_same_model`로 실측값을 투명 보고합니다.
59. **테스트 파일 (`tests/`)**:
    *   [`tests/conftest.py`](../../tests/conftest.py) (`[Refactor]`): `MIGRATION_TEST_DB_DSN`, `OPS_TEST_DB_DSN`, `KNOWLEDGE_TEST_DB_DSN`, `MCP_READONLY_TEST_DB_DSN`, `REDIS_TEST_URL`(`db 2`), `RABBITMQ_TEST_URL`(vhost `ops_flow_test`, `RABBITMQ_MGMT_PORT` Management API로 멱등 생성) 픽스처; 테스트 간 11개 테이블 `TRUNCATE` + 테스트 Redis `FLUSHDB` + 테스트 RabbitMQ 5개 큐 `purge()`; `FakeStreamingChatModel`/`FakeEmbeddings`/`FakeReranker` 경로 갱신(`extract_tokens`는 `FakeReranker` 내부 지연 import로 전환해 top-level `kiwipiepy` 오염 방지).
    *   [`tests/unit/test_tokenizer_chunker.py`](../../tests/unit/test_tokenizer_chunker.py) (`[Refactor]`): `app/knowledge`·`app/shared/content.py` 경로 갱신(`from scripts.seed_data import sha256_text` 제거), `Kiwi(model_type="cong", num_workers=1)`, UTF-8 `200KiB` 검증 추가.
    *   [`tests/unit/test_rrf_and_abstention.py`](../../tests/unit/test_rrf_and_abstention.py) (`[Refactor]`): `TestLocalMLAsyncExecutorOverride` 삭제; `build_hybrid_rrf_sql`/`build_lexical_rrf_sql` 및 `HybridRetriever` Protocol DI(`create_retrieval_app(retriever=...)`), `apply_rerank_cutoff`, `LiteLLMReranker` Cohere `index` 역매핑 및 `[0.0, 1.0]` Sigmoid 위반 Fail-Closed 검증.
    *   `tests/unit/test_sse_and_locks.py` *(현 [`test_sse_streaming.py`](../../tests/unit/test_sse_streaming.py) · [`test_distributed_locks.py`](../../tests/unit/test_distributed_locks.py)로 분할)* (`[Refactor]`): `app.ops.*` 및 v4 스키마(`{"code", "detail"}`, 비동기 `InMemoryThreadLock`, `build_ops_graph`) 전면 전환; `smoke_litellm` 테스트 교체; 비동기 `ThreadLock`/Lua CAS 모의, `ThreadLockUnavailableError → 503`, `reasoning_content`/`redacted_thinking` 차단, `event: error` `retryable`/`partial` 필드, SHA-256 `approval_id` 검증 추가.
    *   `tests/unit/test_import_isolation_and_sdk_guards.py` *(현 [`test_import_isolation.py`](../../tests/unit/test_import_isolation.py) · [`test_litellm_sdk_guards.py`](../../tests/unit/test_litellm_sdk_guards.py) · [`test_langfuse_observe_spans.py`](../../tests/unit/test_langfuse_observe_spans.py)로 분할)* (`[Create]`): **격리 서브프로세스(`subprocess.run([sys.executable, "-c", "import sys, app.ops.server, app.ops.main; assert not (FORBIDDEN & set(sys.modules))"])`)**로 6종 금지 모듈(`kiwipiepy`, `aio_pika`, `sentence_transformers`, `optimum`, `onnxruntime`, `torch`) 미로드 검증, `LiteLLMAwareCallbackHandler` 선주입·접두사 정규화, `ChatOpenAI(max_retries=0, require_finish_signal=True)`, `InMemorySpanExporter` 기반 Langfuse `@observe()` 단일 `trace_id` 트리 및 fail-open 검증.
    *   `tests/unit/test_graph_guardrails.py` *(현 [`test_routing_and_guardrails.py`](../../tests/unit/test_routing_and_guardrails.py) · [`test_hitl_write_approval.py`](../../tests/unit/test_hitl_write_approval.py) · [`test_compression_and_memory.py`](../../tests/unit/test_compression_and_memory.py)로 분할)* (`[Create]`): `max_iterations=3`, 병렬 Read+Write 1건 pop HITL, `RAG_SERVICE_UNAVAILABLE` 즉시 종료, `HumanMessage` 경계 `RemoveMessage` 압축 검증.
    *   [`tests/unit/test_eval_benchmark.py`](../../tests/unit/test_eval_benchmark.py) (`[Create]`): `data/eval_golden_set.json` 5-버킷 20문항 시드 정합성, `seed_key` 정규화, `Hit@5`·`MRR`·`Negative Abstention`·`MultiDocAll@5`, 비용 계산, `SlidingWindowRpmPacer`, 조건부 2-Tier 라우팅 게이트(`evaluate_routing_gates`) 검증.
    *   [`tests/integration/test_db_roles_and_views.py`](../../tests/integration/test_db_roles_and_views.py) (`[Refactor]`): `ops_api_rw` ↔ `knowledge_rw` 상호 `42501`, `show_bigm` 검증을 `knowledge_rw`(`search_path = knowledge, extensions`) 커넥션으로 전환, `mcp_readonly` 원본 테이블 `42501`·VIEW 3종 `SELECT` 허용, `public` 거부, `prepare_threshold=None` 무분기 호환 및 `pg_prepared_statements = 0` 검증.
    *   `tests/integration/test_crud_outbox_hybrid_rag.py` *(현 [`test_ops_crud_and_outbox.py`](../../tests/integration/test_ops_crud_and_outbox.py) · [`test_relay_and_rag_worker.py`](../../tests/integration/test_relay_and_rag_worker.py) · [`test_hybrid_retrieval_api.py`](../../tests/integration/test_hybrid_retrieval_api.py)로 분할)* (`[Refactor]`): CRUD → `outbox-relay` → RabbitMQ 5-큐 → `rag-worker` → `retrieval-service` E2E, `(source_version, op_rank)` 역순 차단·동일 버전 삭제·삭제 선도착 tombstone·삭제 후 동일 본문 재제정(`last_content_hash=NULL`)·실패 후 재시도 자가 교착 방지(센티넬 `(0,0)`)·청크별 `rag_chunks.content_hash` vs 문서 `source_sync_state.last_content_hash` 분리·`POLICY_DOC` 메타데이터 개정·`rag.index.delete` 전용 큐 우선 처리, `outbox-relay` Stale `DEAD_LETTER`/미시작 배치 복구/`PUBLISHED` `payload_json=NULL`, `200KiB` 초과 `413`, `retrieval-service` `401`/`403`, BFF `sync-status` 정상 및 부분 장애(`knowledge_status="unavailable"`), DB 풀 포화 `503 (db_pool_exhausted)`, `EXPLAIN ANALYZE` 3채널 인덱스 스캔 검증.
    *   [`tests/integration/test_mcp_and_hitl.py`](../../tests/integration/test_mcp_and_hitl.py) (`[Create]`): `mcp-server` Bearer `401`, VIEW 격리, 공휴일 폴백, Webhook allowlist + SHA-256 `X-Idempotency-Key`, HITL 승인/거절, IDOR `403` 검증.
    *   [`tests/integration/test_memory_and_compression.py`](../../tests/integration/test_memory_and_compression.py) (`[Create]`): `AsyncPostgresSaver` 재기동 체크포인트·`running_summary` 복구, `AsyncPostgresStore` `profile` KV 세션 횡단 주입·`GET/DELETE` 본인 검증(`403`), `ToolMessage` 간접 인젝션 비저장, 10턴 압축 `len(messages) <= 6`·`turn_messages == []`·`ops.chat_audit_logs` 20행 보존 및 `ops.checkpoint_blobs` 감소 검증.
    *   [`tests/integration/test_distributed_locks_and_shutdown.py`](../../tests/integration/test_distributed_locks_and_shutdown.py) (`[Create]`, `@pytest.mark.multi_replica`): (a) `REDIS_TEST_URL (db 2)` + `OPS_TEST_DB_DSN` + `FakeStreamingChatModel` 기반 로컬 2인스턴스 결정적 검증(HITL 1회 실행, `lock:thread:{thread_id}` TTL 만료 복구, 하트비트 상실 `event: error (lock_lost)`, `SIGTERM` → `timeout_lame_duck` `/ready 503` → 활성 SSE 드레인)과 (b) 라이브 `api`/`api-2`(`8000`, `8003`) 교차 컨테이너 `/ready`·`/metrics`·`RedisThreadLock` `409`·`SIGTERM` `/ready 503` 검증으로 분리 구성.
    *   [`tests/integration/test_litellm_and_fail_closed.py`](../../tests/integration/test_litellm_and_fail_closed.py) (`[Create]`): 개별 테스트 함수 단위로 상호 배타 마커 부여 — `@pytest.mark.live_llm`(Pre-Stream `429/503/504` 폴백 및 Langfuse 실제 모델명 귀속), `@pytest.mark.infra_chaos`(`Infinity` 중지 시 `api /ready 200`·단순 채팅·MCP RDB 정상·RAG 도구 `RAG_SERVICE_UNAVAILABLE` Fail-Closed 및 ML 재시도 0회 검증).
60. **문서 (`docs/`, Phase 5 동기화 완료)**: [`docs/architecture.md`](../architecture.md) (`[Refactor]`), [`docs/implementation-plan.md`](../implementation-plan.md) (`[Refactor]`).

---

### 2. 핵심 스키마 · 설정 · API · 브로커 계약 요약

#### 이벤트 봉투 스키마 (`KnowledgeSyncEvent`, UTF-8 `<= 200KiB = 204,800 bytes`)

```json
{
  "event_id": "550e8400-e29b-41d4-a716-446655440000",
  "source_type": "POLICY_DOC",
  "source_key": "POL-EXPENSE",
  "source_record_id": 12,
  "source_version": 2,
  "op_type": "UPSERT",
  "op_rank": 0,
  "content_hash": "a3f5c8e9102b4d6e8f1234567890abcdef1234567890abcdef1234567890abcd",
  "trace_id": "4bf92f3577b34da6a3ce929d0e0e4736",
  "occurred_at": "2026-12-16T07:00:00Z",
  "payload": {
    "title": "사내 경비 규정",
    "body": "## 제4조 (식비 및 회식비 지원)\n2항: 팀 회식비는 1인당 월 50,000원 한도 내에서 실비 지원합니다.",
    "metadata": {
      "department": null,
      "category": null,
      "doc_code": "POL-EXPENSE",
      "effective_date": "2026-12-01",
      "seed_key": null
    }
  }
}
```

*   직렬화 규칙: `json.dumps(event.model_dump(mode="json"), ensure_ascii=False).encode("utf-8")` 바이트 `<= 204,800` 검증. `BOARD_POST` `UPSERT`의 `payload.body`는 원문 `board_posts.content`만 담고 `metadata`에 `department`/`category`/`seed_key`를 포함하며, 생산자(`compute_content_hash`)와 `rag-worker`(청킹 입력 생성) 모두 `format_board_post_content(title, department, category, body)`를 단일 적용합니다. `DELETE` 이벤트는 `payload = null`, `content_hash = null`, `op_rank = 1`로 고정하며 `ops.domain_outbox.payload_json`에는 내부 `payload` 객체(`UPSERT`) 또는 `NULL`(`DELETE`)을 저장하고 `trace_id`는 전용 컬럼에 보관합니다.

#### `docker/litellm/litellm_config.yaml` 핵심 설정 골격

```yaml
model_list:
  - model_name: ops-fast
    litellm_params:
      model: gemini/gemini-3.5-flash-lite
      api_key: os.environ/GEMINI_API_KEY
      reasoning_effort: disable # Gemini 3+ -> thinkingLevel: minimal, includeThoughts: false
      rpm: 60
      tpm: 120000
      timeout: 20
  - model_name: ops-fast-fallback
    litellm_params:
      model: gemini/gemini-3.1-flash-lite
      api_key: os.environ/GEMINI_API_KEY
      reasoning_effort: disable
      rpm: 60
      tpm: 120000
      timeout: 20
  - model_name: ops-fast-fallback-test
    litellm_params:
      model: gemini/invalid-model-for-fallback-smoke
      api_key: os.environ/GEMINI_API_KEY
      timeout: 5
  - model_name: ops-main
    litellm_params:
      model: gemini/gemini-3.5-flash-lite
      api_key: os.environ/GEMINI_API_KEY
      reasoning_effort: low # Gemini 3+ -> thinkingLevel: low, includeThoughts: true
      rpm: 30
      tpm: 120000
      timeout: 20
  - model_name: ops-main-fallback
    litellm_params:
      model: gemini/gemini-3.1-flash-lite
      api_key: os.environ/GEMINI_API_KEY
      reasoning_effort: low
      rpm: 30
      tpm: 120000
      timeout: 20
  - model_name: ops-embed
    litellm_params:
      model: infinity/BAAI/bge-m3
      api_base: http://infinity:7997
      timeout: 30
  - model_name: ops-rerank
    litellm_params:
      model: infinity/BAAI/bge-reranker-v2-m3
      api_base: http://infinity:7997
      timeout: 8

router_settings:
  routing_strategy: simple-shuffle
  redis_host: redis
  redis_port: 6379
  redis_db: 1
  num_retries: 1
  retry_policy:
    TimeoutErrorRetries: 0
  model_group_retry_policy:
    ops-embed:
      RateLimitErrorRetries: 0
      TimeoutErrorRetries: 0
      InternalServerErrorRetries: 0
      ServiceUnavailableErrorRetries: 0
      DefaultRetries: 0
    ops-rerank:
      RateLimitErrorRetries: 0
      TimeoutErrorRetries: 0
      InternalServerErrorRetries: 0
      ServiceUnavailableErrorRetries: 0
      DefaultRetries: 0
  allowed_fails: 2
  allowed_fails_policy:
    TimeoutErrorAllowedFails: 5
  cooldown_time: 30 # 운영 litellm-ml 분리 Deployment에서는 disable_cooldowns: true 적용
  fallbacks:
    - ops-fast: ["ops-fast-fallback"]
    - ops-fast-fallback-test: ["ops-fast"]
    - ops-main: ["ops-main-fallback"]

litellm_settings:
  cache: false
  callbacks: []

general_settings:
  master_key: os.environ/LITELLM_MASTER_KEY
  return_raw_model_name: true
```

#### `.env.example` 및 Settings 전체 환경변수 계약

호스트 측 CLI·`pytest` 실행 시에는 `@postgres`/`@redis`/`@rabbitmq`/`@litellm` 호스트명을 `localhost`로 오버라이드합니다. Compose 내부는 `DOCKER_MIGRATION_DB_DSN`, `DOCKER_OPS_DB_DSN`, `DOCKER_KNOWLEDGE_DB_DSN`, `DOCKER_MCP_READONLY_DB_DSN`, `DOCKER_REDIS_LOCK_URL`, `DOCKER_RABBITMQ_URL`, `DOCKER_LITELLM_LLM_BASE_URL`, `DOCKER_LITELLM_ML_BASE_URL`, `DOCKER_RETRIEVAL_SERVICE_URL`, `DOCKER_MCP_SERVER_URL` 오버라이드로 컨테이너 내부 서비스명을 주입합니다.

| 키 | 타입 | 기본값 (Compose 기준) | 소유 서비스 | 설명 |
| :--- | :---: | :--- | :--- | :--- |
| `APP_ENV` / `LOG_LEVEL` / `SERVICE_NAME` | `str` | `local` / `INFO` / 서비스별 파이썬 클래스 기본값 | 공통 (`BaseServiceSettings`) | `production` 시 `DEFAULT_USER_ID`, `ALLOW_EVAL_SEARCH_MODE=true`, `dev-` 시크릿 차단 (`SERVICE_NAME`은 선택 오버라이드이며 `.env.example`·Compose 미주입) |
| `POSTGRES_HOST_PORT` / `REDIS_HOST_PORT` / `LITELLM_HOST_PORT` / `API_HOST_PORT` | `int` | `5432` / `6379` / `4000` / `8000` | `docker-compose.yml` | 로컬 호스트 바인딩 포트 |
| `POSTGRES_USER` / `POSTGRES_PASSWORD` / `POSTGRES_DB` | `str` | `postgres` / `postgres` / `ops_flow` | `postgres`, `migration` | PG 슈퍼유저 초기화 |
| `OPS_API_RW_PASSWORD` / `KNOWLEDGE_RW_PASSWORD` / `MCP_RO_PASSWORD` | `str` | `ops_rw_pass` / `knowledge_rw_pass` / `mcp_ro_pass` | `postgres` | Role 초기화 비밀번호 (`01-init-roles.sh` 전달) |
| `MIGRATION_DB_DSN` / `MIGRATION_TEST_DB_DSN` | `str` | `postgresql://postgres:postgres@postgres:5432/ops_flow` (`_test`) | `migration`, `tests` | PgBouncer 우회 직접 연결 DSN |
| `OPS_DB_DSN` / `OPS_TEST_DB_DSN` | `str` | `postgresql://ops_api_rw:ops_rw_pass@postgres:5432/ops_flow` (`_test`) | `api`, `outbox-relay`, `tests` | `ops` 스키마 전용 DSN |
| `KNOWLEDGE_DB_DSN` / `KNOWLEDGE_TEST_DB_DSN` | `str` | `postgresql://knowledge_rw:knowledge_rw_pass@postgres:5432/ops_flow` (`_test`) | `rag-worker`, `retrieval-service`, `tests` | `knowledge` + `extensions` 전용 DSN |
| `MCP_READONLY_DB_DSN` / `MCP_READONLY_TEST_DB_DSN` | `str` | `postgresql://mcp_readonly:mcp_ro_pass@postgres:5432/ops_flow` (`_test`) | `mcp-server`, `tests` | `ops` 활성 VIEW 3종 전용 DSN |
| `REDIS_LOCK_URL` / `REDIS_TEST_URL` | `str` | `redis://redis:6379/0` / `redis://localhost:6379/2` | `api`, `tests` | 분산 락(`db 0`) / 테스트 전용(`db 2`) |
| `RABBITMQ_DEFAULT_USER` / `RABBITMQ_DEFAULT_PASS` / `RABBITMQ_DEFAULT_VHOST` | `str` | `ops_flow` / `ops_flow_pass` / `ops_flow` | `rabbitmq` | RabbitMQ 브로커 부트스트랩 계정·vhost |
| `RABBITMQ_URL` / `RABBITMQ_TEST_URL` / `RABBITMQ_MGMT_PORT` | `str` / `int` | `amqp://ops_flow:ops_flow_pass@rabbitmq:5672/ops_flow` / `...localhost:5672/ops_flow_test` / `15672` | `outbox-relay`, `rag-worker`, `tests` | 브로커 AMQP URL (테스트 전용 vhost `ops_flow_test`는 `conftest.py` 세션 픽스처가 `RABBITMQ_MGMT_PORT`[선택 오버라이드, `.env.example` 미기재] Management API로 멱등 생성) |
| `POLL_INTERVAL_SEC` / `BATCH_SIZE` / `LEASE_TIMEOUT_SEC` / `BACKOFF_MIN_SEC` / `BACKOFF_MAX_SEC` | `float` / `int` | `0.5` / `20` / `60` / `1.0` / `15.0` | `outbox-relay` | Outbox 폴링·클레임·리스·백오프 상수 |
| `HEARTBEAT_PATH` | `str` | Compose: `/tmp/relay.heartbeat` (`outbox-relay`), `/tmp/worker.heartbeat` (`rag-worker`) | `outbox-relay`, `rag-worker` | 데몬 헬스체크 파일 경로 (`.env.example`에는 로컬 예시 `/tmp/relay.heartbeat` 표기, Compose·각 Settings 기본값은 서비스별 분리) |
| `OMP_NUM_THREADS` / `MALLOC_ARENA_MAX` / `DO_NOT_TRACK` / `INFINITY_ONNX_DISABLE_OPTIMIZE` / `INFINITY_MODEL_WARMUP` / `INFINITY_BATCH_SIZE` | `int` / `bool` / `str` | `4` / `2` / `1` / `true` / `false` / `16;12` | `infinity`, `litellm`, Python 이미지 | `OMP_NUM_THREADS`는 `.env.example` 기재; 나머지 5종(`MALLOC_ARENA_MAX`·`DO_NOT_TRACK`·`INFINITY_*`)은 `Dockerfile`/`docker-compose.yml` 컨테이너 내부 런타임 플래그(`.env.example` 미기재) |
| `GEMINI_API_KEY` | `str` | *(필수)* | `litellm` | 업스트림 Gemini LLM API 키 (`OPENAI_API_KEY` 미사용, Gemini 단독 체인 고정) |
| `LITELLM_LLM_BASE_URL` | `str` | `http://litellm:4000/v1` | `api` | `ChatOpenAI`용 (`/v1` 접미사 필수) |
| `LITELLM_ML_BASE_URL` | `str` | `http://litellm:4000` | `rag-worker`, `retrieval-service` | ML HTTP 클라이언트용 (`/v1` 미포함) |
| `LITELLM_MASTER_KEY` | `str` | `dev-litellm-master-key` | `litellm`, `api`, `rag-worker`, `retrieval-service` | LiteLLM Proxy Bearer 키(운영 K8s는 LLM/ML 키 분리) |
| `LLM_FAST_ALIAS` / `LLM_MAIN_ALIAS` | `str` | `ops-fast` / `ops-main` | `api` | 논리 LLM 모델 별칭 |
| `EMBED_ALIAS` / `RERANK_ALIAS` | `str` | `ops-embed` / `ops-rerank` | `rag-worker`, `retrieval-service` | 논리 ML 모델 별칭 |
| `EMBED_MAX_CONCURRENCY` / `EMBED_BATCH_SIZE` / `MAX_CHUNK_CHARS` / `CHUNK_OVERLAP` | `int` | `1` / `16` / `500` / `80` | `rag-worker` | 임베딩 세마포어·마이크로 배치·청킹 파라미터 |
| `VECTOR_SCORE_THRESHOLD` / `RRF_K` / `CHANNEL_LIMIT` / `RERANK_TOP_K` / `RERANK_SCORE_THRESHOLD` | `float` / `int` | `0.35` / `60` / `20` / `12` / `0.35` | `retrieval-service` | 3채널 하이브리드 검색·RRF·리랭킹 컷오프 |
| `RETRIEVAL_SERVICE_URL` / `INTERNAL_API_TOKEN` | `str` | `http://retrieval-service:8002` / `dev-internal-token` | `api`, `retrieval-service` | 내부 검색 서비스 URL·인증 토큰 |
| `ALLOW_EVAL_SEARCH_MODE` | `bool` | 코드 기본 `false` (`.env.example` 로컬 `true`, prod `false` 강제) | `retrieval-service` | 평가용 `vector`/`lexical` 모드 허용 여부 |
| `MAX_ITERATIONS` | `int` | `3` | `api` | LangGraph Bounded Loop 도구 호출 상한 |
| `LAME_DUCK_TIMEOUT_SEC` / `SSE_DRAIN_TIMEOUT_SEC` / `BG_DRAIN_TIMEOUT_SEC` | `int` | `5` / `55` / `10` | `api` | Graceful Shutdown 비중첩 단계별 예산 |
| `MCP_ENABLED` / `MCP_SERVER_URL` / `MCP_API_TOKEN` | `bool` / `str` | 코드 기본 `false` / `.env.example`·Compose 기본 `true`, `http://mcp-server:8001/mcp`, `dev-mcp-secret` | `api`, `mcp-server` | FastMCP 연결·인증 설정 (`OpsSettings.mcp_enabled` 코드 기본 `False`로 오프라인 테스트 격리) |
| `MCP_HOST` / `MCP_PORT` / `NAGER_API_BASE_URL` | `str` / `int` | `0.0.0.0` / `8001` / `https://date.nager.at/api/v3` | `mcp-server` | 선택 런타임 바인딩·외부 공휴일 API 베이스 URL 오버라이드(런타임에 `/PublicHolidays/{year}/KR` 접미사 결합; `mcp_server/server.py` 코드 기본값, `.env.example` 미기재) |
| `WEBHOOK_CHANNELS_JSON` | `str` | `.env.example`: `{"general_affairs":"","ops_alert":""}` (Compose: `${WEBHOOK_CHANNELS_JSON:-}` → 코드 폴백) | `mcp-server` | 승인된 Webhook 키(`Literal["general_affairs", "ops_alert"]`) URL 매핑 |
| `ADMIN_API_KEY` / `DEFAULT_USER_ID` | `str` | `dev-admin-key` / `EMP-001` | `api` | 쓰기 API 가드(`X-Admin-Key`) / 로컬 기본 사용자 |
| `LANGFUSE_PUBLIC_KEY` / `LANGFUSE_SECRET_KEY` / `LANGFUSE_BASE_URL` | `str` | `""` / `""` / `https://cloud.langfuse.com` | `api` | Langfuse OTel (미설정 시 No-Op) |
| `EVAL_MODEL_PRICING_JSON` | `str` | *(미설정 시 코드 상수 `DEFAULT_MODEL_PRICING_USD` 사용)* | `scripts/eval_benchmark.py` | 벤치마크 비용 산출용 선택 JSON 모델 단가표 오버라이드(`.env.example` 미기재) |

#### 내부 서비스 · 확장 공개 API · 표준 HTTP/SSE 오류 계약

| 서비스 / 엔드포인트 | 인증 / 상태 코드 | Request / Response 스키마 계약 |
| :--- | :--- | :--- |
| `retrieval-service` `POST /v1/search` | `INTERNAL_API_TOKEN` Bearer / `200`, `401`, `403`, `422`, `503` | Req: `{query: str, top_k: int = 5, mode: "hybrid_rerank"\|"vector"\|"lexical" = "hybrid_rerank"}`. Res: `{query: str, mode: str, abstained: bool, signal: "OK"\|"NO_RELEVANT_DOCUMENTS", items: [{source_id: str, doc_key: str, source_type: "BOARD_POST"\|"POLICY_DOC", source_key: str, source_record_id: int, source_version: int, chunk_index: int, title: str, section_title: str, content: str, score: float, rrf_score: float, channel_ranks: dict[str, int], metadata: dict}]}`. 오류 바디: `{"code": "unauthorized"\|"forbidden"\|"ml_service_unavailable"\|"db_pool_exhausted"\|"service_unavailable"\|"validation_error"\|"http_error", "detail": str}`. |
| `retrieval-service` `GET /v1/sync-status` | `INTERNAL_API_TOKEN` Bearer / `200`, `401`, `503` | Query: `limit: int = 20`. Res: `{worker_counts: {synced: int, failed: int, dead_letter: int}, recent_states: [{source_type: str, source_key: str, last_source_version: int, last_op_rank: int, last_status: "SYNCED"\|"FAILED"\|"DEAD_LETTER", last_error_code: "ml_service_unavailable"\|"db_error"\|"invalid_event_payload"\|"worker_error"\|null, retry_count: int, updated_at: str}]}`. |
| `api` `GET /api/v1/rag/sync-status` | 공개 / `200` | Query: `limit: int = 20` (`1..100`, `retrieval-service`에 전달). Res: `{outbox_pending: int, outbox_publishing: int, outbox_dead_letter: int, knowledge_status: "ok"\|"unavailable", worker_counts: {synced, failed, dead_letter}\|null, recent_states: list}` (`unavailable` 시 `worker_counts=null`, `recent_states=[]`). |
| `api` `GET /health` · `GET /ready` | 공개 / `200`, `503` | `/health`: `{status: "ok", service: "api"}`. `/ready`: `{status: "ready"\|"not_ready", ops_db: "ok"\|"error", draining: bool}` (비정상 시 `503`, `Retry-After: 5`). (`retrieval-service` `/health`: `{status: "ok", service: "retrieval-service"}`, `/ready`: `{status, knowledge_db}`; `mcp-server` `/health`: `{status: "ok"}`.) |
| `api` `GET /api/v1/chat/history/{thread_id}` | `X-User-Id` 소유권 / `200`, `403`, `404` | Res: `{thread_id: str, items: [{turn_id: str, role: "user"\|"assistant", content: str, route: str\|null, trace_id: str\|null, sources_json: list, latency_ms: int\|null, created_at: str}]}`. |
| `api` `GET` / `DELETE /api/v1/memory/{user_id}` | `X-User-Id` 본인 / `200`, `204`, `403` | `GET` Res: `{user_id: str, items: [{key: str, text: str, updated_at: str}]}`. |
| `api` `GET /metrics` | 클러스터 내부망(Ingress 차단) / `200` | Prometheus text exposition: `api_active_sse_connections` (Gauge), `api_http_requests_total` (Counter, labels: `method`, `path` [라우트 템플릿 정규화 / `"__unmatched__"`], `status`), `api_rag_unavailable_total` (Counter), `api_db_pool_exhausted_total` (Counter), `api_lock_lost_total` (Counter), `api_lock_backend_unavailable_total` (Counter). |
| `api` 전역 HTTP 오류 바디 | `400`, `401`, `403`, `404`, `405`, `409`, `413`, `422`, `503` | `{"code": "bad_request"\|"unauthorized"\|"forbidden"\|"not_found"\|"method_not_allowed"\|"conflict"\|"thread_locked"\|"hitl_state_conflict"\|"version_conflict"\|"payload_too_large"\|"validation_error"\|"db_pool_exhausted"\|"server_draining"\|"lock_backend_unavailable"\|"service_unavailable"\|"http_error", "detail": str}`. |
| `api` SSE `event: error` | 스트림 내 이벤트 | `{"code": "configuration_error"\|"stream_interrupted"\|"lock_lost"\|"server_shutdown"\|"stream_error", "message": str, "retryable": bool, "partial": bool}`. |

#### RabbitMQ 5-큐 토폴로지 및 메시지 헤더 계약

| 큐 / 익스체인지 | 타입 · 핵심 인자 | 바인딩 / DLX 목적지 | 용도 |
| :--- | :--- | :--- | :--- |
| `ops.knowledge.events` | `topic`, durable | — | `outbox-relay` 발행 대상 익스체인지 |
| `rag.index.dlq` | `quorum`, durable **(최우선 선언)** | 직접 발행 또는 메인 큐 DLX | 포이즌·재시도 소진(`x-retry-count >= 4`) 최종 격리 큐 |
| `rag.index.upsert` | `quorum`, `x-delivery-limit: 5`, `x-dead-letter-exchange: ""`, `x-dead-letter-routing-key: "rag.index.dlq"`, `x-dead-letter-strategy: "at-least-once"`, `x-overflow: "reject-publish"` | `ops.knowledge.events` (`ops.knowledge.upsert`) | `UPSERT` 메인 소비 큐 (독립 커넥션·채널 1, `prefetch_count=1`) |
| `rag.index.upsert.retry` | `quorum`, `x-message-ttl: 30000`, `x-dead-letter-exchange: ""`, `x-dead-letter-routing-key: "rag.index.upsert"`, `x-dead-letter-strategy: "at-least-once"`, `x-overflow: "reject-publish"` | 직접 발행 (`default ""`) | `UPSERT` 고정 30s 재시도 대기 큐 (`x-retry-count` `1..4`) |
| `rag.index.delete` | `quorum`, `x-delivery-limit: 5`, `x-dead-letter-exchange: ""`, `x-dead-letter-routing-key: "rag.index.dlq"`, `x-dead-letter-strategy: "at-least-once"`, `x-overflow: "reject-publish"` | `ops.knowledge.events` (`ops.knowledge.delete`) | `DELETE` 전용 메인 소비 큐 (독립 커넥션·채널 2, `prefetch_count=8`, HoL 우회) |
| `rag.index.delete.retry` | `quorum`, `x-message-ttl: 10000`, `x-dead-letter-exchange: ""`, `x-dead-letter-routing-key: "rag.index.delete"`, `x-dead-letter-strategy: "at-least-once"`, `x-overflow: "reject-publish"` | 직접 발행 (`default ""`) | `DELETE` 고정 10s 재시도 대기 큐 (`x-retry-count` `1..4`) |

*   필수 AMQP 메시지 속성·헤더: `message_id = event_id`, `content_type = "application/json"`, `delivery_mode = PERSISTENT`, 기본 headers `{"x-trace-id": trace_id, "x-retry-count": int, "x-source-queue": "rag.index.upsert"|"rag.index.delete"}` (+ 재시도/DLQ 이관 시 `"x-error-code": str` 추가).

---

### 3. Phase 1 ~ Phase 5 실행 로드맵

각 Phase는 종료 시점에 코드베이스가 빌드 가능하고 해당 Phase의 테스트 스위트가 전부 통과하는 안정 상태를 유지합니다.

#### Phase 1 `[v3.0 → v4.0 리팩토링]`: 스키마/Role 격리 · LiteLLM Proxy · `RedisThreadLock` · PID 1 드레인 · `app/ops/` MVP

*   **범위**: `pyproject.toml`(Phase 1 의존성 + `ruff`), `Dockerfile`, `.env.example`, `.gitignore`, `.dockerignore`, `docker/postgres/01-init-roles.sh`, `migrations/001_init.sql`, `migrations/__init__.py`, `migrations/runner.py`, `docker/litellm/litellm_config.yaml`, `docker-compose.yml`(`postgres`, `redis`, `litellm`, `migration`, `api`), `app/shared/{__init__,config,logging,database,content,events}.py`, `app/ops/{__init__,config,errors,server,main,auth,locks,llm,observability,metrics}.py`, `app/ops/domain/{__init__,schemas}.py`(Chat/Health/Ready/Error 스키마 선행 구현), `app/ops/agent/{__init__,graph}.py`(Phase 1 최소 골격: `intent_router → simple_answer | stub_ops_answer`), `app/ops/api/{__init__,v1/__init__,v1/chat,v1/metrics}.py`, `app/static/index.html`(`checkHealth()` `/ready` 선전환), `scripts/__init__.py`, `scripts/smoke_litellm.py`, `scripts/smoke_gemini.py` 삭제, `tests/conftest.py`(Phase 1: 4종 DB DSN + `REDIS_TEST_URL` + 11개 테이블 `TRUNCATE` + `extract_tokens` 지연 import), `tests/unit/test_sse_and_locks.py`(`app.ops.*` 및 v4 스키마 전면 전환 + `smoke_gemini` → `smoke_litellm` 교체), `tests/unit/test_import_isolation_and_sdk_guards.py`(격리 서브프로세스 + `llm_output=None`), `tests/integration/test_db_roles_and_views.py`(`knowledge_rw` `show_bigm` + 단독 SQL VIEW 픽스처). *(기존 `app/rag/ml_models.py`와 ML 의존성은 Phase 2-A 게이트 전까지 임시 유지.)*
*   **Exit Criteria**:
    1.  `docker compose down -v` 후 `migration` 원샷 실행 시 3개 스키마(`ops`, `knowledge`, `extensions`)와 3개 Role 권한 격리(`ops_api_rw` ↔ `knowledge_rw` 상호 `42501`, `mcp_readonly` VIEW 3종 전용) `test_db_roles_and_views.py` 통과.
    2.  `scripts/smoke_litellm.py` 통과: `with_structured_output(RouteDecision)` 엄격 단언, `ops-fast`/`ops-main` `reasoning_effort` 파라미터 수락, 합성 2턴 도구 호출 `thought_signature` 유지, `ops-fast-fallback-test` 결정적 폴백, LiteLLM `v1.113.5` `x-litellm-model-name` 응답 헤더 우선 귀속(본문 폴백 포함) 및 Langfuse v5 실제 모델명 귀속, `reasoning_content`/`redacted_thinking` 미노출 확인.
    3.  `uv run pytest tests/unit/test_sse_and_locks.py tests/unit/test_import_isolation_and_sdk_guards.py tests/integration/test_db_roles_and_views.py` 통과(격리 서브프로세스 6종 금지 모듈 미로드 및 `GET /metrics` 포함).

#### Phase 2-A `[v3.0 → v4.0 리팩토링 — 선행 실측 게이트]`: `Infinity` INT8 사전 양자화 캐시 검증

*   **범위**: (1) 시작 시 `pyproject.toml`에 `[project.optional-dependencies] ml-prep`(`torch>=2.0`, 플랫폼 마커 제거) 선선언·`uv lock` 동기화 → `scripts/prepare_infinity_onnx.py` 실행(`./.cache/infinity_onnx` 생성), `docker-compose.yml`에 `infinity`(`michaelf34/infinity:0.0.80`) 추가, `app/shared/ml_client.py`, `scripts/gate_infinity_resources.py --mode phase2a`.
*   **Exit Criteria**:
    1.  M1 ARM64 Docker에서 `infinity` 단독 RAM `< 4.0GiB`, 캐시 워밍 기동 `< 60s`, `RERANK_TOP_K=12` p95 `< 2.0s`, `[0.0, 1.0]` Sigmoid 점수 및 `SCENARIO2_QUERY` Top-2(`policy:POL-EXPENSE:v1#c3`, `post:seed_dec_dinner:v1#c0`) 순위 통과(p95 초과 시에만 `jinaai/jina-reranker-v2-base-multilingual` 조건부 전환 + 컷오프 재보정 + 커밋 고정 검토 후 재통과).
    2.  **위 게이트 통과 직후 (완료)**: `app/rag/ml_models.py`, `scripts/gate_ml_resources.py`, `test_rrf_and_abstention.py`의 `TestLocalMLAsyncExecutorOverride`를 삭제하고 `pyproject.toml` 기본 `dependencies`에서 로컬 ML 3종을 제거했습니다.

#### Phase 2-B `[v3.0 → v4.0 리팩토링]`: RabbitMQ 5-큐 · `outbox-relay` · `app/knowledge/{worker,api}` · CRUD/BFF · 레거시 일괄 정리

*   **범위**: `pyproject.toml`(`aio-pika>=9.5` 추가), `docker/rabbitmq/rabbitmq.conf`, `docker-compose.yml`(`rabbitmq`, `outbox-relay`, `rag-worker`, `retrieval-service` 추가), `app/shared/broker/{__init__,protocol,rabbitmq}.py`, `app/relay/*`, `app/knowledge/{__init__,config,chunker,tokenizer}.py`, `app/knowledge/worker/*`, `app/knowledge/api/*`, **`app/ops/retrieval_client.py`**, `app/ops/domain/{schemas,repository}.py`(CRUD·BFF 스키마 확장 및 리포지토리 구현), `app/ops/api/v1/{posts,policies,rag}.py`, `scripts/seed_data.py --wait`, `app/static/index.html`(BFF 배지 + 복구 UX), **레거시 `app/main.py`·`app/core/*`·`app/domain/*`·`app/agent/*`·`app/api/*`·`app/rag/*` 일괄 삭제**, `tests/conftest.py`(RabbitMQ 픽스처 증분)·`test_tokenizer_chunker.py`·`test_rrf_and_abstention.py`·`test_crud_outbox_hybrid_rag.py` 갱신.
*   **Exit Criteria**:
    1.  CRUD `POST`/`PUT`/`DELETE` 및 규정 개정·삭제가 `ops.domain_outbox` → `outbox-relay` → RabbitMQ → `rag-worker` → `retrieval-service`를 거쳐 `<= 5s` 이내 검색에 반영되고, 대량 `UPSERT` 백로그 중에도 `rag.index.delete` 전용 큐가 `<= 5s` 내 비활성화를 완료함.
    2.  역순 이벤트·동일 버전 삭제·삭제 선도착 tombstone·삭제 후 재제정(`MAX(version)+1`)·UTF-8 `> 200KiB` `413` 거부·메인 큐 DLX·`outbox-relay` 장애 복구·`retrieval-service` `401`/`403`·BFF `sync-status` 정상/부분 장애·`EXPLAIN ANALYZE` 3채널 인덱스 스캔 통과.
    3.  `uv run pytest -m "not live_llm and not multi_replica and not infra_chaos"` 전체 통과.

#### Phase 3 `[신규 구현]`: 독립 `mcp-server` · `AsyncPostgresSaver` · Bounded Loop · HITL · 2-레플리카 동시성

*   **범위**: `mcp_server/*` + `docker-compose.yml`에 `mcp-server`·`api-2` 추가, `app/ops/mcp_client.py`, `app/ops/agent/{state,prompts,tools,nodes,graph}.py`(기존 `RetrievalClient`를 `search_workspace_knowledge` 도구에 연결, 병렬 Read+Write 1건 pop HITL + SHA-256 `approval_id`, `max_iterations=3`, `RAG_SERVICE_UNAVAILABLE` Fail-Closed), `POST /api/v1/chat/resume`, `index.html` HITL 승인/거절 패널, `test_graph_guardrails.py`, `test_mcp_and_hitl.py`, `test_distributed_locks_and_shutdown.py`, `test_litellm_and_fail_closed.py`.
*   **Exit Criteria**:
    1.  `api` 2-레플리카 동시 기동(`8000`, `8003`, 총 PG 풀 `<= 44 / 100`) 상태에서 동일 `thread_id` 동시 `/stream`·`/resume` `409` 차단, HITL 승인 1회 실행, 하트비트 상실 시 즉시 `event: error (lock_lost)`, `SIGTERM` 90s 예산 내 SSE 드레인 통과.
    2.  `Infinity` 중지 시 `api /ready 200`·단순 채팅·MCP RDB 정상 유지 및 RAG 도구 `RAG_SERVICE_UNAVAILABLE` 반환 검증.

#### Phase 4 `[신규 구현]`: `AsyncPostgresStore` 장기 기억 · State 압축 · 동기 감사 로그

*   **범위**: `app/ops/agent/memory.py`(`AsyncPostgresStore` KV + `HumanMessage` 한정 백그라운드 추출 + 네이티브 `aput` + 10s 드레인), `summarize_and_prune`(`HumanMessage` 경계 `RemoveMessage` + 500토큰 `running_summary`), `ops.chat_audit_logs` 동기 기록, `GET /api/v1/chat/history/{thread_id}`, `GET/DELETE /api/v1/memory/{user_id}`, `tests/integration/test_memory_and_compression.py`.
*   **Exit Criteria**:
    1.  `api` 재시작 후 체크포인트·`running_summary` 복구, 새 스레드에서 사용자 프로필 반영, `ToolMessage` 간접 인젝션 비저장, 10턴 압축 시 `len(messages) <= 6`·`turn_messages == []`·`ops.chat_audit_logs` 20행 보존 및 `ops.checkpoint_blobs` 용량 감소 확인(`test_memory_and_compression.py` 통과).

#### Phase 5 `[신규 구현]`: Langfuse `@observe()` 전 구간 계측 · 5-버킷 정량 벤치마크 · 문서 동기화 · 종합 검증

*   **범위**: `app/ops/observability.py` `@observe()` 커스텀 Span(검색/MCP/라우팅), `data/eval_golden_set.json`, `scripts/eval_benchmark.py`, `scripts/gate_infinity_resources.py --mode full`, [`docs/architecture.md`](../architecture.md) 및 [`docs/implementation-plan.md`](../implementation-plan.md) v4.0 동기화.
*   **Exit Criteria**:
    1.  3대 정량 벤치마크 통과: `hybrid_rerank Hit@5 >= vector Hit@5` 및 `MRR >= vector MRR`, `Negative Abstention >= 80%`(부정 질의 4문항 버킷 기준 `4/4 = 100%`, 향후 5문항 이상 확장 시 `>= 80%`), 라우팅 ON 단순 질의 정확 분류(`all_simple_routed`)·총 토큰·토큰 비용 `<` OFF(평균 Latency `<` OFF는 `ops-fast`/`ops-main` 이기종 모델 분리·`"unknown"` fail-closed·`--strict-latency-gate` 시 필수 강제, 동일 주 모델 `gemini-3.5-flash-lite` 승인 구성에서는 `informational_same_model`로 실측값 투명 보고), 압축 ON 10턴 `ops.checkpoint_blobs` 용량·누적 입력 토큰 `<` OFF.
    2.  v4.0 4대 검증 기준 통과: LiteLLM 폴백·Langfuse 실제 모델명 귀속, 10컨테이너 `< 6.5GiB`·`Infinity` `< 4.0GiB`·p95 `< 2.0s`·Fail-Closed, 2-레플리카 분산 락·90s 드레인, `ops`/`knowledge` 교차 스키마 접근 차단·`rag.index.delete` 전용 큐·BFF `sync-status`.

---

### 4. 검증 계획 및 테스트 격리 절차

*   **테스트 격리 절차 (`tests/conftest.py`)**:
    1.  DB 마이그레이션: `MIGRATION_TEST_DB_DSN`으로 `apply_migrations()`(양 스키마 DDL + `AsyncPostgresSaver`/`Store` `setup()` + 3개 Role 사후 권한 부여) 1회 적용.
    2.  테스트 함수 간 DB 초기화: `MIGRATION_TEST_DB_DSN`으로 `ops.employees, ops.board_posts, ops.policy_docs, ops.domain_outbox, ops.chat_audit_logs, ops.checkpoints, ops.checkpoint_blobs, ops.checkpoint_writes, ops.store, knowledge.source_sync_state, knowledge.rag_chunks` 11개 테이블에 `TRUNCATE <대상 테이블> RESTART IDENTITY CASCADE` 실행.
    3.  Redis 초기화: 테스트 전용 `REDIS_TEST_URL`(`db 2`)에 `FLUSHDB` 실행(로컬 운영 `db 0`/`db 1` 무영향).
    4.  RabbitMQ 초기화: 테스트 전용 vhost(`RABBITMQ_TEST_URL`, `ops_flow_test`) 내 5개 큐(`rag.index.upsert`, `rag.index.upsert.retry`, `rag.index.delete`, `rag.index.delete.retry`, `rag.index.dlq`) `purge()` 실행.
*   **빌드 및 정적 분석**:
    *   `docker compose build` — 빌드 대상 3개 이미지(`docker/postgres/Dockerfile`, 루트 `Dockerfile` 앱 공통 이미지, `mcp_server/Dockerfile`) 빌드 성공 및 앱 이미지 내 `torch`/`sentence-transformers`/`optimum`/`onnxruntime` 미포함 확인(나머지 `redis`, `rabbitmq`, `litellm`, `infinity`는 고정 태그 pull).
    *   `uv run ruff check app mcp_server migrations scripts tests`
*   **자동화 테스트 실행 (마커 분리)**:
    *   기본 단위·통합 회귀(외부 LLM 키·컨테이너 중단·2-레플리카 불필요): `uv run pytest -m "not live_llm and not multi_replica and not infra_chaos"`
    *   다중 레플리카 동시성·종료 드레인: `docker compose --profile multi-replica up -d api api-2` 상태에서 `uv run pytest -m multi_replica`
    *   인프라 장애 Fail-Closed(`Infinity` 중지/재기동): `uv run pytest -m infra_chaos`
    *   실제 LiteLLM + Gemini 스모크: `uv run pytest -m live_llm` 및 `uv run python scripts/smoke_litellm.py`
*   **정량 게이트 및 벤치마크**:
    *   자원·지연 게이트: `uv run python scripts/gate_infinity_resources.py --mode full` (`docker stats` 10컨테이너 합계 `< 6.5GiB`, `infinity` `< 4.0GiB`, warm `< 60s`, rerank p95 `< 2.0s`)
    *   정량 벤치마크: `uv run python scripts/eval_benchmark.py` (v3.0 3대 지표 비교 리포트)

---

*Drafted with EGM*

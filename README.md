# ai-agent-ops-flow

![Python](https://img.shields.io/badge/Python-3.12--3.13-18181b?style=flat-square)
![FastAPI](https://img.shields.io/badge/FastAPI-0.115%2B-18181b?style=flat-square)
![LangGraph](https://img.shields.io/badge/LangGraph-1.3%2B-18181b?style=flat-square)
![FastMCP](https://img.shields.io/badge/FastMCP-4.2%2B-18181b?style=flat-square)
![PostgreSQL](https://img.shields.io/badge/PostgreSQL-17%20%7C%20pgvector%20%7C%20pg__bigm-18181b?style=flat-square)
![Docker Compose](https://img.shields.io/badge/Docker%20Compose-11%20Containers-52525b?style=flat-square)

게시판과 사내 규정 관리, 5노드 ReAct AI 에이전트, 비동기 하이브리드 RAG, 독립 MCP 도구 서버를 하나로 묶은 운영 AI 레퍼런스 애플리케이션입니다.

웹 콘솔에서 질문하면 직원 DB 조회와 규정, 게시글 검색을 동시에 돌려 근거와 함께 답합니다. 외부 알림 발송 같은 쓰기 작업은 사람 승인 절차인 HITL을 통과해야 실행하고, 검색이나 인프라에 장애가 나면 추측 답변 대신 실패를 반환합니다.

로컬 ONNX 모델 캐시를 한 번 만들어 두면 Docker Compose로 앱 5개, 초기화 러너 1개, 인프라 5개까지 총 11개 컨테이너를 한꺼번에 띄울 수 있습니다. 임베딩과 리랭킹은 로컬 CPU에서 오프라인으로 돌기 때문에 외부 API 키는 `GEMINI_API_KEY` 하나만 있으면 됩니다.

## 목차

- [주요 기능](#주요-기능)
- [실행 화면 미리보기](#실행-화면-미리보기)
- [아키텍처와 프로젝트 구조](#아키텍처와-프로젝트-구조)
- [시작하기](#시작하기)
- [테스트와 RAG 품질 평가](#테스트와-rag-품질-평가)
- [정본 문서 안내](#정본-문서-안내)

## 주요 기능

- **에이전트 채팅과 사람 승인**: 단일 채팅 모델의 도구 호출로 사내 조회와 규정 검색을 조합해 스트리밍으로 답합니다. 외부 웹훅 발송 같은 쓰기 작업은 실행 직전에 멈춰 사용자 승인을 받은 뒤 한 번만 실행합니다.
- **비동기 하이브리드 RAG**: 게시글과 규정을 저장하면 백그라운드 파이프라인이 문서를 색인합니다. 검색할 때는 의미 검색, 한국어 형태소 검색, 2-gram 부분일치 세 채널 결과를 합친 뒤 로컬 리랭커로 다시 정렬합니다.
- **독립 MCP 도구 서버**: 사내 DB 조회와 공휴일 계산, 웹훅 발송을 별도 컨테이너의 FastMCP 서버로 분리했습니다. DB 접근은 읽기 전용 뷰 3개로만 제한하고, 직원 조회용 사번은 API 서버가 직접 주입합니다.
- **운영 콘솔과 관측성**: 번들러 없는 ES Modules로 만들고 엄격한 CSP를 적용한 콘솔에서 채팅, 게시글, 사내 규정, RAG 동기화 상태를 다룹니다. 모든 서비스가 요청 간 `X-Trace-Id`를 전파하고 JSON 로그를 남기며, Prometheus `/metrics`와 선택형 Langfuse 트레이싱을 지원합니다.

## 실행 화면 미리보기

웹 콘솔 채팅 화면에서는 사내 직원 DB 조회와 하이브리드 RAG 검색을 한 턴에 동시에 돌리고, 출처 링크와 리랭크 점수를 스트리밍으로 보여 줍니다.

<p align="center">
  <img src="./assets/readme/console-chat-rag.png" width="100%" alt="Ops Flow 웹 콘솔 채팅 화면: MCP 잔여 연차 조회와 POL-LEAVE 규정 및 공지 RAG 근거 답변">
</p>

<details>
<summary>HITL 쓰기 승인 화면 보기</summary>
<br>
<p>에이전트가 <code>send_team_webhook</code>을 호출하려 하면 체크포인트를 남기고 실행을 멈춥니다. 사용자가 승인 버튼을 눌러야 <code>X-Idempotency-Key</code>를 붙여 외부 웹훅을 한 번만 발송합니다.</p>
<p align="center">
  <img src="./assets/readme/console-chat-hitl.png" width="100%" alt="Ops Flow 웹 콘솔 HITL 승인 카드: 총무팀 웹훅 알림 발송 승인 대기 화면">
</p>
</details>

<details>
<summary>RAG 동기화 상태 대시보드 보기</summary>
<br>
<p>Outbox 대기 건수와 워커 색인 결과를 5초마다 새로 불러옵니다. 최근 반영 목록에서 해당 게시글이나 규정 원문으로 바로 이동할 수 있습니다.</p>
<p align="center">
  <img src="./assets/readme/console-sync.png" width="100%" alt="Ops Flow 웹 콘솔 동기화 상태 대시보드: 검색 반영 완료 25건과 최근 문서 반영 내역">
</p>
</details>

## 아키텍처와 프로젝트 구조

서비스는 업무 영역 `ops`, 검색과 색인 영역 `knowledge`, 독립 도구 서버 `mcp-server` 세 곳으로 나뉩니다. PostgreSQL 인스턴스 하나를 `ops`, `knowledge`, `extensions` 스키마로 나누고, 각 서비스에는 자기 스키마만 열려 있는 전용 DB Role을 부여했습니다. 외부 LLM과 로컬 임베딩, 리랭킹 호출은 모두 LiteLLM 게이트웨이 하나를 거칩니다.

### 시스템 구성도

실선은 실시간 요청 경로, 점선은 비동기 색인 및 외부 연동 경로입니다. 기동 시 1회 실행 후 종료되는 `migration` 컨테이너를 포함해 총 11개 컨테이너로 구성됩니다.

```mermaid
flowchart TB
    Client["Client / Web Console"]

    subgraph Ops["Ops · ops_api_rw"]
        API["api :8000<br/>FastAPI + 5-Node LangGraph + /metrics"]
        Relay["outbox-relay<br/>Outbox Publisher"]
    end

    subgraph Knowledge["Knowledge · knowledge_rw"]
        Retrieval["retrieval-service :8002<br/>3-Channel RRF + Rerank"]
        Worker["rag-worker<br/>Kiwi + Chunking + UPSERT"]
    end

    subgraph Tool["MCP · mcp_readonly"]
        MCP["mcp-server :8001<br/>FastMCP · 3 ops.v_* Views"]
    end

    subgraph Gateway["AI Gateway & Local ML"]
        LiteLLM["litellm :4000<br/>LLM / ML Gateway"]
        Infinity["infinity :7997<br/>ONNX INT8 bge-m3 + reranker"]
    end

    subgraph Infra["Core Infrastructure"]
        PG[("postgres :5432<br/>ops / knowledge / extensions")]
        Redis[("redis :6379<br/>DB0 Lock / DB1 Gateway")]
        RMQ[("rabbitmq :5672<br/>upsert / delete / retry / dlq")]
    end

    Gemini["Gemini API<br/>External LLM"]
    Webhook["Webhook Target<br/>or Local Mock"]

    Client -->|"HTTP / SSE"| API
    API --> PG
    API --> Redis
    API --> LiteLLM
    API -->|"Bearer"| Retrieval
    API -->|"Bearer /mcp"| MCP

    Relay -.->|"poll outbox"| PG
    Relay -.->|"publish"| RMQ
    RMQ -.->|"consume"| Worker
    Worker -.->|"embed"| LiteLLM
    Worker -.->|"upsert chunks"| PG

    Retrieval --> LiteLLM
    Retrieval --> PG
    MCP --> PG
    MCP -.->|"HTTPS POST"| Webhook
    LiteLLM --> Redis
    LiteLLM --> Infinity
    LiteLLM -.->|"ops-chat"| Gemini
```

PostgreSQL 스키마 3개는 저장 대상이 다릅니다.

- **`ops`**: 게시글, 사내 규정, 직원 정보, `ops.domain_outbox`, LangGraph 체크포인트, 채팅 감사 로그를 저장합니다.
- **`knowledge`**: 색인된 청크 `knowledge.rag_chunks`와 문서별 동기화 상태를 저장합니다.
- **`extensions`**: `pgvector`와 `pg_bigm` 확장을 격리해 설치합니다.

### 핵심 데이터 흐름

1. **문서 저장과 비동기 색인**: `api`가 게시글이나 규정을 `ops.domain_outbox`와 함께 한 트랜잭션에 씁니다. `outbox-relay`가 이벤트를 꺼내 RabbitMQ의 `rag.index.upsert`나 `rag.index.delete` 큐로 발행하면, `rag-worker`가 큐에서 받아 청킹, Kiwi 형태소 분석, 배치 임베딩을 끝낸 뒤 `knowledge.rag_chunks`를 갱신합니다.
2. **채팅 질의와 병렬 조회**: `api`가 스레드 소유권을 확인하고 Redis 분산 락을 잡은 뒤 5노드 LangGraph를 돌립니다. 읽기 단계에서 `retrieval-service`의 3채널 검색과 `mcp-server` 조회 도구를 동시에 호출하고, 근거 문서와 답변 토큰을 SSE로 흘려보냅니다.
3. **외부 쓰기 작업과 승인 재개**: 에이전트가 `send_team_webhook`을 호출하려 하면 체크포인트를 남긴 채 실행을 멈추고 `approval_required` 이벤트를 보낸 뒤 락을 풉니다. 사용자가 승인하면 `/api/v1/chat/resume`이 소유권과 대기 중인 `approval_id`를 다시 확인하고 그래프를 재개합니다. 이어서 `mcp-server`가 허용 채널 목록을 검증하고 SHA-256 `X-Idempotency-Key`를 붙여 외부 HTTP 요청을 한 번만 발송합니다. DB에는 쓰지 않으므로 `mcp-server`는 `mcp_readonly` 권한을 유지합니다.

### 에이전트 그래프와 도구 구성

`api` 내부의 LangGraph 에이전트는 아래 5개 노드로 구성되며, 추론 반복 횟수는 `MAX_ITERATIONS` 기본값 3회로 제한됩니다.

```text
prepare_turn → agent_reasoner ──▶ execute_read_tools ──▶ agent_reasoner
                              ├──▶ execute_write_tool ──▶ interrupt · HITL 승인 대기 → 재개
                              └──▶ finalize_turn → SSE done
```

에이전트가 호출하는 전체 도구는 RAG 검색 1개와 FastMCP 도구 5개로 총 6개입니다.

| 도구 | 구분 | 실행 서비스 | 데이터 원천 또는 동작 | 승인 필요 |
| :--- | :--- | :--- | :--- | :--- |
| `search_workspace_knowledge` | 읽기 | `retrieval-service` | 벡터 HNSW 의미 검색, Kiwi 전문 검색, `pg_bigm` 2-gram 부분일치를 RRF 순위 병합 후 리랭킹 | 아니오 |
| `get_employee_profile` | 읽기 | `mcp-server` | `ops.v_employee_ops_profile` 뷰 조회. 사번은 LLM 인자 대신 API 서버가 직접 주입 | 아니오 |
| `get_board_stats` | 읽기 | `mcp-server` | `ops.v_active_board_posts` 뷰에서 기간별, 분류별 게시글 통계와 최근 제목 집계 | 아니오 |
| `list_active_policies` | 읽기 | `mcp-server` | `ops.v_active_policies` 뷰에서 현재 활성 사내 규정 목록 조회 | 아니오 |
| `get_kr_holidays_and_workdays` | 읽기 | `mcp-server` | Nager.Date API로 한국 공휴일과 영업일 계산. 장애 시 로컬 2025–2027 JSON 폴백 | 아니오 |
| `send_team_webhook` | 쓰기 | `mcp-server` | 허용 채널 목록 검증 후 리다이렉트 차단 상태로 외부 HTTP POST 1회 발송 | **예** |

### 서비스, 소스 경로, 인프라 구성

| 서비스 | 포트 | 소스 경로 | 역할 | DB 스키마와 권한 |
| :--- | :--- | :--- | :--- | :--- |
| **`api`** | `8000` | `app/ops/api/`, `app/static/` | 웹 콘솔, 게시글과 규정 CRUD, 채팅 SSE와 5노드 LangGraph, `/metrics` | `ops`, `ops_api_rw` |
| **`outbox-relay`** | — | `app/ops/worker/` | `ops.domain_outbox`를 `FOR UPDATE SKIP LOCKED`로 폴링해 RabbitMQ에 발행 | `ops`, `ops_api_rw` |
| **`rag-worker`** | — | `app/knowledge/worker/` | `upsert`와 `delete` 큐 소비, 청킹, Kiwi 분석, 임베딩, 최신 버전 기준 청크 갱신 | `knowledge`, `knowledge_rw` |
| **`retrieval-service`** | `8002` | `app/knowledge/api/` | 3채널 하이브리드 RRF 검색과 Cross-Encoder 리랭킹 | `knowledge`, `knowledge_rw` |
| **`mcp-server`** | `8001` | `mcp_server/` | 독립 컨테이너와 `.venv`, 사내 조회 도구 4개, 승인 후 웹훅 발송 | `ops.v_*` 뷰 3개, `mcp_readonly` |
| **`migration`** | — | `migrations/` | 기동 시 1회 실행, Alembic 업그레이드, LangGraph 체크포인터와 3-Role 권한 초기화 | 슈퍼유저 세션 advisory lock |

| 인프라 | 포트 | 이미지와 구성 | 역할 |
| :--- | :--- | :--- | :--- |
| **`postgres`** | `5432` | PostgreSQL 17, `pgvector 0.8.0`, `pg_bigm v1.2` | `ops`, `knowledge`, `extensions` 스키마 분리 저장소 |
| **`redis`** | `6379` | Redis 7.4 Alpine | DB 0 스레드 분산 락, DB 1 LiteLLM 라우터 상태 |
| **`rabbitmq`** | `5672`, `15672` | RabbitMQ 3.13 Management Alpine | `upsert`, `delete`, `retry`, `dlq` Quorum 큐와 관리 UI |
| **`litellm`** | `4000` | LiteLLM v1.113.5 | `ops-chat`, 폴백 모델, `ops-embed`, `ops-rerank` 통합 게이트웨이 |
| **`infinity`** | `7997` 내부 전용 | Infinity 0.0.80, ONNX Optimum CPU | `BAAI/bge-m3`와 `BAAI/bge-reranker-v2-m3` 오프라인 추론 |

### 디렉터리 구조

도메인 간 직접 import는 금지하며 공용 코드만 `app/shared/`에 둡니다. `mcp_server/`는 `app.*` 전체와 완전히 격리됩니다.

```text
ai-agent-ops-flow/
├── app/
│   ├── ops/                    # 업무 도메인, ops 스키마, ops_api_rw
│   │   ├── api/
│   │   │   ├── chat/           # 채팅 SSE, HITL 승인, 5노드 LangGraph 에이전트
│   │   │   ├── posts/          # 게시글 CRUD와 Outbox 기록
│   │   │   ├── policies/       # 사내 규정 버전 관리와 Outbox 기록
│   │   │   ├── rag/            # RAG 동기화 상태 조회 BFF
│   │   │   ├── core/           # 앱 수명주기, 인증, 예외 매핑, Prometheus 메트릭
│   │   │   └── infra/          # LLM, Redis 락, MCP, Retrieval, Langfuse 어댑터
│   │   ├── worker/             # outbox-relay 백그라운드 발행 워커
│   │   └── common/             # Ops 도메인 설정과 공통 모델
│   ├── knowledge/              # 지식 검색 도메인, knowledge 스키마, knowledge_rw
│   │   ├── api/                # retrieval-service 3채널 RRF와 리랭킹 API
│   │   ├── worker/             # rag-worker 청킹, Kiwi 분석, 임베딩 워커
│   │   └── common/             # Knowledge 설정, ML 클라이언트, Kiwi 토크나이저
│   ├── shared/                 # 공용 계약, DB 풀, 브로커, HTTP 미들웨어, 로깅
│   └── static/                 # 번들러 없는 ES Modules 웹 콘솔과 정적 자산
├── mcp_server/                 # 독립 FastMCP 도구 서버, 별도 Dockerfile과 uv.lock
├── migrations/                 # Alembic 리비전, LangGraph 체크포인터와 3-Role 초기화 러너
├── scripts/                    # ONNX INT8 양자화, 초기 시드, RAG 3모드 평가 CLI
├── data/                       # 초기 시드 데이터와 골든 평가셋 20문항
├── docker/                     # PostgreSQL+pg_bigm, LiteLLM, RabbitMQ 컨테이너 설정
├── docs/                       # 아키텍처, 흐름, 패키지, 코딩, 검증 정본 문서
├── tests/                      # unit, integration, frontend 자동화 테스트
├── docker-compose.yml          # 11개 컨테이너 로컬 실행 정의
└── Makefile                    # setup, prepare-onnx, up, seed, check, test-int 진입점
```

### 주요 설계 결정, 보안, 장애 격리

| ADR | 결정 | 핵심 이유 |
| :--- | :--- | :--- |
| **ADR-1** | Outbox와 `upsert`, `delete` 2큐 분리 | 임베딩 지연이 CRUD 응답을 막지 않고, 삭제가 대량 색인 뒤에 밀리지 않게 격리 |
| **ADR-2** | 단일 모델 `ops-chat`, 최근 8턴 유지, 120초 락 | 의도 분류기 오분류와 LLM 요약에 따른 규정 수치 왜곡을 막고, 비정상 종료 시 락 고착 방지 |
| **ADR-3** | 관측 SDK 분리와 Fail-Open | 에이전트 노드를 관측 SDK와 떼어 놓고, Langfuse 장애가 나도 채팅 응답은 유지 |
| **ADR-4** | Redis, 메트릭, SSE 어댑터 직접 유지 | 무거운 래퍼 대신 얇은 어댑터로 SSE 락 해제 소유권, 독립 메트릭 레지스트리, 앱 계층 무재시도를 통제 |
| **ADR-5** | SQLAlchemy 외 `psycopg_pool` 예외 2곳 허용 | 기본 ORM인 SQLAlchemy 2.0 Async 대신 네이티브 RRF CTE 쿼리와 LangGraph 체크포인터 SDK 계약 충족 |

각 결정의 배경과 대안 비교는 [docs/architecture.md](docs/architecture.md)에 정리했습니다.

> [!WARNING]
> `.env.example`의 비밀번호와 토큰은 로컬 개발 전용입니다. `APP_ENV=production`으로 기동할 때 기본 시크릿, 누락된 내부 토큰, 평문 무인증 `redis://`, 비어 있지 않은 `DEFAULT_USER_ID`, `ALLOW_EVAL_SEARCH_MODE=true`, 비어 있거나 HTTPS가 아닌 `WEBHOOK_CHANNELS_JSON` 중 하나라도 남아 있으면 해당 서비스는 기동 시 바로 종료됩니다.

| 보안 영역 | 적용 메커니즘 |
| :--- | :--- |
| **DB 최소 권한** | `ops_api_rw`, `knowledge_rw`, `mcp_readonly` 3-Role 분리. `mcp_readonly`는 `ops.v_*` 뷰 3개만 조회하며 `public`과 `ops.alembic_version` 권한 회수 |
| **스레드 소유권과 HITL 검증** | `/api/v1/chat/stream`은 락 전후로 체크포인트와 감사 로그의 `user_id`를 두 번 확인해 불일치 시 `403`. `/api/v1/chat/resume`은 소유권이나 대기 `approval_id` 불일치 시 `409` |
| **사번 서버 주입** | `get_employee_profile` 사번은 LLM 인자에서 빼고 API 서버가 `user_id`를 직접 주입 |
| **프롬프트 인젝션 격리** | 검색 결과를 `<untrusted_retrieved_data>` 태그로 감싸 시스템 지시문과 분리 |
| **웹훅 SSRF와 중복 전송 차단** | 허용 채널 목록 검증, `follow_redirects=False`로 리다이렉트 차단, HITL 승인 필수, SHA-256 `X-Idempotency-Key` 부여, 앱 계층 무재시도 |
| **로그 마스킹과 콘솔 CSP** | JSON 로그의 민감 키와 DB DSN을 `"[REDACTED]"`로 가리고, 웹 콘솔에는 인라인 스크립트와 스타일을 금지하는 CSP 적용 |

<details>
<summary>장애 모드별 격리 동작 보기</summary>
<br>

| 장애 상황 | 영향 범위 | 격리 및 복구 동작 |
| :--- | :--- | :--- |
| **주 LLM 오류** | 해당 채팅 턴 | 스트림 시작 전 타임아웃이 아닌 429나 5xx는 LiteLLM이 1회 재시도 후 폴백 모델로 전환. 타임아웃은 즉시 폴백 |
| **LLM 스트림 끊김** | 해당 채팅 턴 | 스트림 도중 끊기면 클라이언트에 `stream_interrupted` 오류 이벤트 전송 |
| **`Infinity`, `retrieval-service` 장애** | RAG 검색만 중단 | 일반 채팅, MCP, CRUD는 정상 유지. RAG는 `RAG_SERVICE_UNAVAILABLE`을 반환해 추측 답변 차단 |
| **`rag-worker` 색인 실패** | 해당 문서 반영 지연 | `retry` 큐에서 30초 뒤 재시도하며 반복 실패나 손상 페이로드는 `dlq`로 격리. 콘솔 동기화 대시보드에서 추적 |
| **RabbitMQ 장애** | 색인 지연, CRUD 정상 | `outbox-relay`가 선점한 배치를 되돌려 놓고 지수 백오프로 재시도 |
| **Redis 장애** | 채팅 시작과 재개 중단 | `503`을 반환해 채팅 진입 차단 |
| **같은 스레드 동시 요청** | 후속 요청 거부 | `409`를 반환하며 서버가 비정상 종료돼도 120초 TTL 만료 시 락 회수 |
| **DB 커넥션 풀 포화** | 요청 거부 | `503`과 `Retry-After: 5` 헤더 반환 |
| **`api` `SIGTERM` 수신** | 신규 채팅 차단, 활성 SSE 유지 | 즉시 `/ready`와 신규 채팅 요청을 `503`으로 전환하고, 5초 lame-duck 대기와 최대 55초 SSE 드레인 타이머를 동시에 시작 |
| **Langfuse 장애** | 트레이싱만 중단 | Fail-Open No-Op로 전환해 채팅 응답에는 영향 없음 |
| **마이그레이션 DDL 락 경합** | 마이그레이션 중단 | Alembic에 `lock_timeout=5s`를 걸어 운영 쿼리가 오래 묶이지 않게 차단 |

</details>

## 시작하기

### 사전 요구사항

**로컬 실행 필수**
- **Docker, Docker Compose**: 컨테이너 11개를 함께 띄우므로 Docker 메모리 8 GiB 이상과 ONNX 모델 캐시용 디스크 여유 공간 수 GB를 권장합니다. 호스트의 `5432`, `6379`, `5672`, `8000` 포트를 사용하므로 기존 로컬 서비스와 충돌하지 않는지 확인하세요.
- **Python 3.12~3.13, `uv`**: 호스트 스크립트를 실행하고 루트와 `mcp_server` 가상환경을 각각 동기화할 때 씁니다.
- **Google Gemini API 키**: [docker/litellm/litellm_config.yaml](docker/litellm/litellm_config.yaml)의 주 모델 `gemini/gemini-3.5-flash-lite`와 폴백 `gemini/gemini-3.1-flash-lite` 호출에 씁니다.

**개발과 테스트 선택**
- **Node.js 22 이상**: 프론트엔드 정적 테스트 `make test-frontend`를 돌릴 때만 필요합니다.

### 빠른 실행

#### 1. 환경 변수 준비

```bash
cp .env.example .env
```

생성된 `.env` 파일에 `GEMINI_API_KEY` 값을 넣습니다.

> [!IMPORTANT]
> `GEMINI_API_KEY`가 비어 있어도 `make up`, `make seed`, `/ready` 확인까지는 통과하고 첫 채팅 요청 시점에 LLM 오류가 납니다. 실행 전에 `.env`에 키를 채워 두세요.

#### 2. 가상환경 동기화와 ONNX INT8 모델 캐시 생성

```bash
make setup
make prepare-onnx
```

`make prepare-onnx`는 `make up` 전에 반드시 실행해야 합니다. `BAAI/bge-m3`와 `BAAI/bge-reranker-v2-m3`를 내려받아 현재 CPU 아키텍처에 맞게 INT8 양자화한 뒤 `.cache/infinity_onnx/`에 저장합니다. 처음 실행할 때만 인터넷 연결과 몇 분의 변환 시간이 걸리고, 한 번 만들어 두면 다음부터는 그대로 재사용합니다. `infinity` 컨테이너는 `HF_HUB_OFFLINE=1` 설정으로 외부망 없이 이 캐시만 읽습니다.

#### 3. 스택 기동, 준비 확인, 초기 데이터 적재

```bash
make up
curl -s http://127.0.0.1:8000/ready
make seed
```

`make up`은 컨테이너 시작 직후 바로 반환되므로 `/ready`가 `200`을 돌려줄 때까지 잠시 기다린 뒤 `make seed`를 실행합니다. `make seed`는 직원 10명, 사내 규정 10건, 게시글 15건을 중복 없이 넣고, 25건 모두 검색 인덱스에 반영될 때까지 기본 60초 동안 `/api/v1/rag/sync-status`를 확인합니다. CPU 사양이 낮아 60초를 넘겼다면 `make seed`를 다시 실행하거나 `uv run python scripts/seed_data.py --wait --timeout 180`으로 대기 시간을 늘릴 수 있습니다.

### 로컬 서비스 엔드포인트

| 서비스 | 주소 | 주요 경로 |
| :--- | :--- | :--- |
| **Ops API & 웹 콘솔** | `http://127.0.0.1:8000` | `/`, `/docs`, `/health`, `/ready`, `/metrics` |
| **FastMCP 도구 서버** | `http://127.0.0.1:8001` | `/mcp`, `/health`, `/ready` |
| **내부 검색 서비스** | `http://127.0.0.1:8002` | `/v1/search`, `/v1/sync-status`, `/health`, `/ready` |
| **LiteLLM 게이트웨이** | `http://127.0.0.1:4000` | `/health/liveliness`, `/health/readiness` |
| **RabbitMQ 관리 UI** | `http://127.0.0.1:15672` | 기본 계정 `ops_flow` / `ops_flow_pass` |

### 동작 확인 시나리오

로컬에서 바로 테스트할 수 있게 일반 사용자는 콘솔 우상단 프로필 메뉴에서 사번을 골라 전환하고, 게시글과 규정 쓰기 API만 `X-Admin-Key`로 보호합니다. 서버는 선택된 `user_id`를 기준으로 스레드 소유권, HITL 승인, 사번 주입을 강제해 다른 사용자의 스레드 접근을 차단합니다.

1. **MCP와 하이브리드 RAG 동시 질의**: 기본 사용자 김민수 `EMP-001`로 `"내 남은 연차 확인하고, POL-LEAVE 연차 이월 규정과 연말 집중 휴가 기간 안내를 함께 알려줘."`를 입력하면 잔여 연차 12.5일과 근거 문서 2건이 나옵니다.
2. **HITL 쓰기 승인 흐름**: `"총무팀(general_affairs) 채널로 연말 집중 휴가 기간 안내 웹훅 알림 보내줘."`를 입력합니다. 승인 카드가 뜨면 승인이나 거절을 눌러 재개 동작을 확인합니다. 채널 URL이 비어 있는 기본 로컬 설정에서는 외부 요청을 보내지 않고 `mock_sent`를 반환합니다.
3. **관리자 CRUD와 비동기 색인**: 우상단 `읽기 전용` 버튼을 눌러 로컬 `ADMIN_API_KEY` 기본값 `dev-admin-key`를 입력합니다. 게시글이나 규정을 저장한 뒤 **동기화 상태** 탭에서 색인이 끝나는지 확인합니다.

### 주요 환경 변수와 종료

전체 환경 변수 목록은 [.env.example](.env.example)에 있습니다.

<details>
<summary>자주 바꾸는 환경 변수 레퍼런스 보기</summary>
<br>

| 환경 변수 | 기본값 | 설명 |
| :--- | :--- | :--- |
| `GEMINI_API_KEY` | 비어 있음 | Gemini LLM 호출용 필수 API 키 |
| `APP_ENV` | `local` | `production` 설정 시 운영 보안 가드레일 활성화 |
| `ADMIN_API_KEY` | `dev-admin-key` | 게시글과 규정 쓰기 API의 `X-Admin-Key` 인증 키 |
| `INTERNAL_API_TOKEN` | `dev-internal-token` | `api` → `retrieval-service` 내부 Bearer 토큰 |
| `MCP_API_TOKEN` | `dev-mcp-secret` | `api` → `mcp-server` Bearer 토큰 |
| `LITELLM_MASTER_KEY` | `dev-litellm-master-key` | 앱 서비스 → LiteLLM 게이트웨이 마스터 키 |
| `WEBHOOK_CHANNELS_JSON` | `.env.example` 참고 | 허용할 웹훅 채널과 대상 URL JSON 매핑 |
| `ALLOW_EVAL_SEARCH_MODE` | 코드 `false`, `.env.example` `true` | 평가용 `vector`, `lexical` 검색 모드 허용 여부 |
| `LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY` | 비어 있음 | 둘 다 넣으면 채팅 트레이싱 활성화, 비워 두면 비활성화 |

</details>

```bash
make down                 # 컨테이너 중지, PostgreSQL 데이터 볼륨 유지
docker compose down -v    # 컨테이너와 PostgreSQL 볼륨까지 초기화
```

<details>
<summary>자주 겪는 문제 해결</summary>
<br>

- **로컬 포트 충돌**: 호스트에서 PostgreSQL `5432`, Redis `6379`, RabbitMQ `5672` 포트를 이미 쓰고 있다면 `.env`의 `*_HOST_PORT` 값을 바꾼 뒤 `make up`을 실행하세요.
- **`make up` 시 ONNX 캐시 없음 오류**: `.cache/infinity_onnx/{bge-m3,bge-reranker-v2-m3}`가 없으면 기동이 막힙니다. `make prepare-onnx`를 먼저 실행하세요.
- **`make seed` 60초 타임아웃**: 첫 임베딩 워밍업 중 CPU 부하로 60초를 넘길 수 있습니다. 시드는 중복 데이터를 건너뛰므로 `make seed`를 다시 실행하거나 `uv run python scripts/seed_data.py --wait --timeout 180`을 쓰세요.
- **벤치마크 실행 시 HTTP `403`**: `docker-compose.yml`과 코드의 `ALLOW_EVAL_SEARCH_MODE` 기본값은 `false`입니다. `.env`에 `ALLOW_EVAL_SEARCH_MODE=true`가 있는지 확인하고 `retrieval-service`를 재기동하세요.
- **컨테이너 상태와 로그 확인**: `docker compose ps`와 `docker compose logs -f api rag-worker retrieval-service`로 준비 상태와 오류 원인을 바로 확인할 수 있습니다.

</details>

## 테스트와 RAG 품질 평가

### 자동화 품질 게이트

테스트 실행 전에 `make setup`으로 루트와 `mcp_server/.venv` 가상환경이 동기화되어 있어야 합니다.

```bash
make lock-check && make check
```

- **`make lock-check`**: 루트와 `mcp_server/`의 `uv.lock`이 최신 의존성과 맞는지 검사합니다.
- **`make check`**: Ruff 린트와 포맷, strict Mypy, `tests/unit/`, `tests/frontend/`를 한꺼번에 돌립니다. 단위 테스트에서 패키지 import 격리, [docs/flows.md](docs/flows.md)와 실제 라우트 및 MCP 도구의 일치 여부, `skip`과 `xfail` 사용 금지까지 함께 검사합니다.

통합 테스트 `make test-int`는 실행 중인 PostgreSQL, Redis, RabbitMQ에 붙어 DB 권한, 분산 락, Outbox, HITL, SSRF 차단이 실제로 동작하는지 검증합니다. FastMCP 서버는 테스트 픽스처가 `mcp_server/.venv`로 임의 포트에 직접 띄워 검증하며, 유료 LLM 호출 마커 `live_llm`과 장애 주입 마커 `infra_chaos`는 기본 제외하므로 `GEMINI_API_KEY` 없이도 통과합니다.

```bash
docker compose up -d --build --wait postgres redis rabbitmq
make test-int
```

통합 테스트는 전용 `ops_flow_test` DB와 RabbitMQ `ops_flow_test` vhost를 사용하므로 로컬 개발 데이터와 분리됩니다. `ops_flow_test` DB는 빈 PostgreSQL 볼륨이 `APP_ENV=local`로 최초 초기화될 때 자동 생성됩니다.

`main` 푸시와 PR마다 [.github/workflows/ci.yml](.github/workflows/ci.yml)이 두 잡을 별도 러너에서 돌립니다. `quality`는 정적 분석, 단위 테스트, 프론트엔드 테스트를 실행하고, `integration`은 인프라 3종을 띄워 통합 테스트를 실행합니다.

### 하이브리드 RAG 3모드 벤치마크

스택을 띄우고 `make seed`까지 마친 뒤 5개 유형 20문항으로 만든 [data/eval_golden_set.json](data/eval_golden_set.json)으로 로컬 `retrieval-service` 검색 품질을 비교합니다. 외부 LLM은 호출하지 않습니다.

```bash
uv run python scripts/eval_benchmark.py
```

이 스크립트는 `exact_clause_code`, `korean_2gram_typo`, `pure_semantic`, `multi_doc_cross`, `negative_unanswerable` 다섯 버킷에서 `vector`, `lexical`, `hybrid_rerank` 모드를 비교합니다. 아래 기준을 모두 넘어야 종료 코드 `0`을 반환합니다.

- `hybrid_rerank`의 `Hit@5`와 `MRR`이 단일 `vector` 모드 이상
- `hybrid_rerank`의 `Hit@5 >= 0.80`, `MRR >= 0.70`
- 답변 불가 질의 버킷 `negative_unanswerable`의 거절률 `>= 80%`

`vector`와 `lexical` 비교 모드를 돌리려면 `retrieval-service`에 `ALLOW_EVAL_SEARCH_MODE=true`가 켜져 있어야 합니다. 코드와 Compose 기본값은 `false`이며 `.env.example` 기본값은 `true`입니다.

## 정본 문서 안내

| 문서 | 다루는 내용 |
| :--- | :--- |
| [docs/architecture.md](docs/architecture.md) | 5개 서비스 구성, 3-Role 스키마 경계, ADR 5건, 보안과 장애 격리 기준 |
| [docs/flows.md](docs/flows.md) | 전체 API 라우트, 백그라운드 워커, MCP 도구 5종의 단계별 실행 흐름 |
| [docs/package-structure.md](docs/package-structure.md) | 도메인과 프로세스 격리 원칙, 표준 파일별 책임, 새 기능 추가 절차 |
| [docs/coding-conventions.md](docs/coding-conventions.md) | 트랜잭션 소유권, Fail-Closed와 무재시도, 구조화 로깅, 타입과 CSP 규칙 |
| [docs/comment-conventions.md](docs/comment-conventions.md) | 주석과 Docstring 작성 기준, 코드와 문서 동기화 원칙 |
| [docs/verification-and-review.md](docs/verification-and-review.md) | 착수 전 변경 브리프, 3계층 테스트 원칙, 고위험 변경 적대적 리뷰 절차 |
| [AGENTS.md](AGENTS.md) | AI 코딩 에이전트 불변 경계와 문서 라우팅 맵 |

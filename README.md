# `ai-agent-ops-flow`

[![Version 0.1.0](https://img.shields.io/badge/version-0.1.0-0969DA)](pyproject.toml)
[![Python 3.12](https://img.shields.io/badge/python-3.12-3776AB?logo=python&logoColor=white)](pyproject.toml)
[![CI](https://img.shields.io/badge/CI-ruff%20%7C%20mypy%20%7C%20pytest-2088FF?logo=githubactions&logoColor=white)](.github/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

사내 게시판과 규정을 관리하고, 하이브리드 RAG 검색과 사용자 승인 기반(HITL) 도구를 실행하는 AI 에이전트 백엔드입니다.
웹 콘솔 4개 화면(채팅, 게시글, 규정, RAG 동기화 상태)과 REST/SSE API를 제공하며, 로컬 Docker Compose 10개 컨테이너(초기화용 `migration` 포함 11개)로 전체 스택을 띄울 수 있습니다.

---

## 1. 전체 시스템 구조

서비스를 역할별 4개 영역으로 나누고, `PostgreSQL 17` 안에서도 스키마(`ops`, `knowledge`)와 DB Role 3개를 분리해 서로의 테이블에 직접 접근하지 못하게 막았습니다.

```mermaid
flowchart LR
    User["웹 콘솔 / API 클라이언트"]

    subgraph Ops["Ops 영역 (Role: ops_api_rw, 스키마: ops)"]
        API["api (:8000)\nFastAPI + LangGraph 에이전트"]
        Relay["outbox-relay\nOutbox 이벤트 발행"]
    end

    subgraph Knowledge["Knowledge 영역 (Role: knowledge_rw, 스키마: knowledge)"]
        Worker["rag-worker\n청킹 · 형태소 · 임베딩 색인"]
        Retrieval["retrieval-service (:8002)\n3채널 Hybrid 검색 + 리랭킹"]
    end

    subgraph MCPBox["독립 MCP 영역 (Role: mcp_readonly)"]
        MCP["mcp-server (:8001)\nFastMCP (ops VIEW 전용 · 외부 도구)"]
    end

    subgraph Infra["AI Gateway & 인프라"]
        PG[("postgres (:5432)\nPG 17 + pgvector + pg_bigm")]
        RMQ[("rabbitmq (:5672)\nQuorum 큐 5개")]
        Redis[("redis (:6379)\n스레드 락 · 게이트웨이 캐시")]
        LiteLLM["litellm (:4000)\nLLM / ML 단일 게이트웨이"]
        Infinity["infinity (:7997)\nbge-m3 · bge-reranker INT8 ONNX"]
    end

    User -->|"HTTP / SSE"| API
    API --> PG
    API --> Redis
    API --> LiteLLM
    API --> Retrieval
    API --> MCP

    Relay --> PG
    Relay --> RMQ
    RMQ --> Worker
    Worker --> LiteLLM
    Worker --> PG

    Retrieval --> LiteLLM
    Retrieval --> PG
    MCP --> PG
    LiteLLM --> Infinity
```

| 컨테이너 | 포트 | 맡은 역할 | DB 접근 권한 |
| :--- | :---: | :--- | :--- |
| `api` | `8000` | 게시글·규정 CRUD, 5노드 `LangGraph` 에이전트, SSE 스트리밍, 웹 콘솔, `/metrics` | `ops_api_rw` (`ops`) |
| `outbox-relay` | — | `ops.domain_outbox` 이벤트를 읽어 `RabbitMQ`로 발행 | `ops_api_rw` (`ops`) |
| `rag-worker` | — | `RabbitMQ` 이벤트를 받아 청킹·형태소 분석·임베딩 후 `knowledge.rag_chunks` 갱신 | `knowledge_rw` (`knowledge`) |
| `retrieval-service` | `8002` | 벡터 + FTS + `pg_bigm` 3채널 검색과 크로스인코더 리랭킹 | `knowledge_rw` (`knowledge`) |
| `mcp-server` | `8001` | 직원·게시글·규정 조회, 공휴일 API, 담당팀 알림 웹훅 도구(독립 Docker 이미지) | `mcp_readonly` (`ops` VIEW 3종) |
| `litellm` | `4000` | 외부 LLM(`Gemini Flash Lite`) 및 로컬 ML(`Infinity`) 단일 호출·자동 폴백 | 없음 (`Redis` DB 1) |
| `infinity` | `7997` | `BAAI/bge-m3` 임베딩과 `BAAI/bge-reranker-v2-m3` 리랭킹 INT8 ONNX 서빙 | 없음 |
| `postgres`, `redis`, `rabbitmq` | `5432`, `6379`, `5672` | 영속 저장소, 스레드 분산 락(`db 0`), 비동기 색인 큐 | — |
| `migration` (원샷) | — | `Alembic` 스키마 적용, `LangGraph` 체크포인터 초기화, 3-Role 권한 설정 | 관리자 DSN |

---

## 2. 핵심 데이터 흐름

전체 동작은 큰 가지 2개로 나뉩니다. **문서를 저장해 검색 인덱스를 갱신하는 비동기 흐름**과 **채팅 질문에 답하는 실시간 스트리밍 흐름**입니다.

### 흐름 1. 문서 저장 → 비동기 RAG 색인

게시글이나 규정을 저장할 때 무거운 임베딩 작업을 기다리지 않도록 저장(`ops`)과 색인(`knowledge`)을 비동기로 분리했습니다.

```mermaid
flowchart LR
    C["클라이언트"] -->|"1. 작성/수정/삭제"| API["api"]
    API -->|"2. 원본 + domain_outbox\n한 트랜잭션 커밋"| PG_OPS[("PostgreSQL\nops 스키마")]
    PG_OPS -->|"3. SKIP LOCKED 폴링"| Relay["outbox-relay"]
    Relay -->|"4a. 생성/수정"| QUp["RabbitMQ\nrag.index.upsert"]
    Relay -->|"4b. 삭제"| QDel["RabbitMQ\nrag.index.delete"]
    QUp --> Worker["rag-worker\n(kiwipiepy + LiteLLM/Infinity)"]
    QDel --> Worker
    Worker -->|"5. 구버전 비활성화 +\n새 청크 저장"| PG_KN[("PostgreSQL\nknowledge.rag_chunks")]
```

1. 사용자가 `api`로 게시글이나 규정을 생성·수정·삭제합니다. `api`는 `ops` 원본 테이블과 `ops.domain_outbox`에 한 트랜잭션으로 함께 저장하고 즉시 응답합니다.
2. `outbox-relay`가 `ops.domain_outbox`에서 미발행 이벤트를 읽어 `RabbitMQ`로 보냅니다. 생성·수정은 `rag.index.upsert` 큐로, 삭제는 `rag.index.delete` 큐로 나눕니다.
3. `rag-worker`가 이벤트를 소비합니다. 생성·수정 이벤트는 문서를 청크로 자르고 `kiwipiepy`로 한국어 형태소를 뽑은 뒤 `LiteLLM` → `Infinity`(`BAAI/bge-m3`)에서 임베딩 벡터를 만듭니다.
4. `rag-worker`가 `knowledge.rag_chunks`에 새 청크를 반영하고 이전 버전을 비활성화합니다. 삭제 이벤트는 임베딩 호출 없이 전용 큐에서 바로 비활성화해 대량 색인 작업 뒤에 밀리지 않습니다.

### 흐름 2. 채팅 질문 → 검색·도구 실행 → 스트리밍 응답

사용자가 질문하면 `api` 내부의 5노드 `LangGraph` 에이전트가 필요한 도구만 골라 호출하고 결과를 SSE로 실시간 전송합니다.

```mermaid
flowchart LR
    U["사용자"] -->|"1. POST /api/v1/chat/stream"| API["api + Redis 락\n(스레드 동시 요청 차단)"]
    API --> Agent["5노드 LangGraph 에이전트\n(LiteLLM ops-chat)"]
    Agent -->|"2a. 사내 규정/공지 질문"| Ret["retrieval-service\n(3채널 RRF + Infinity 리랭킹)"]
    Agent -->|"2b. 직원·공휴일 조회"| MCP_R["mcp-server\n(ops VIEW / Nager.Date API)"]
    Agent -->|"2c. 외부 알림 Webhook"| HITL["interrupt() 승인 대기\n→ POST /api/v1/chat/resume → mcp-server"]
    Ret --> Agent
    MCP_R --> Agent
    HITL --> Agent
    Agent -->|"3. SSE 토큰 스트리밍 +\n체크포인터·감사 로그 저장"| U
```

1. 사용자가 `POST /api/v1/chat/stream`으로 질문하면 `api`가 `Redis`에서 대화 스레드(`thread_id`) 단위 분산 락을 잡습니다. 같은 스레드로 동시에 들어온 요청은 `409`로 막습니다.
2. `LangGraph` 에이전트가 `LiteLLM`(`ops-chat` → `Gemini Flash Lite`, 장애 시 폴백 모델 자동 전환)을 호출해 답변에 필요한 도구를 판단합니다. 모델에는 최근 8턴만 잘라 전달하고 전체 원문은 `PostgreSQL` 체크포인터에 그대로 남깁니다.
3. 사내 규정이나 공지 근거가 필요하면 `retrieval-service`를 호출합니다. `PostgreSQL`에서 벡터(`pgvector`), 형태소 전문검색(`tsvector`), 부분일치(`pg_bigm`) 3채널로 후보를 뽑아 RRF로 합치고, `Infinity`(`BAAI/bge-reranker-v2-m3`)로 재정렬해 근거를 돌려줍니다. 관련 문서가 없거나 검색 서버가 장애 상태면 추측해서 답하지 않도록 차단합니다.
4. 직원 프로필, 공휴일 조회, 외부 알림이 필요하면 독립 컨테이너 `mcp-server`(`FastMCP`)를 호출합니다. 읽기 도구는 바로 실행하고, 외부 웹훅 알림 같은 쓰기 도구는 `LangGraph` `interrupt()`로 멈춘 뒤 사용자가 승인(`POST /api/v1/chat/resume`)하면 실행합니다.
5. 최종 답변 토큰은 SSE로 실시간 전송하고, `AsyncPostgresSaver`와 `ops.chat_audit_logs`에 기록을 남긴 뒤 `Redis` 락을 해제합니다.

> 라우터 진입부터 서비스 내부 분기·오류 응답까지의 상세 흐름은 [docs/flows.md](docs/flows.md)에 있습니다.

---

## 3. 사용 기술

| 영역 | 기술 · 라이브러리 | 역할 |
| :--- | :--- | :--- |
| **Backend API & Worker** | `Python 3.12`, `FastAPI`, `Uvicorn`, `Pydantic v2`, `httpx` | HTTP/SSE API, DI, 설정 검증, 비동기 워커 |
| **Agent & AI Gateway** | `LangGraph`, `LangChain`, `LiteLLM Proxy`, `Gemini Flash Lite` | 5노드 Bounded ReAct + HITL, 모델 단일 진입점·자동 폴백 |
| **Hybrid RAG & Local ML** | `Infinity` (INT8 ONNX), `BAAI/bge-m3`, `BAAI/bge-reranker-v2-m3`, `kiwipiepy` | 자체 호스팅 임베딩·크로스인코더 리랭킹, 한국어 형태소 분석 |
| **Database & Messaging** | `PostgreSQL 17`, `pgvector`, `pg_bigm`, `SQLAlchemy 2.0 Async`, `Alembic`, `psycopg 3`, `Redis`, `RabbitMQ`(`aio-pika`) | 스키마·Role 분리, 마이그레이션, 분산 락, 비동기 색인 큐 |
| **MCP Tool Server** | `FastMCP` (Streamable HTTP), 독립 `uv` 가상환경·Docker 이미지 | `ops` 읽기 전용 VIEW 조회, 공휴일 API, 웹훅 도구 격리 |
| **Observability** | `structlog`, `prometheus-client`, `Langfuse v5` | JSON 구조화 로깅·시크릿 마스킹, `/metrics` 8종 지표, 비침투 트레이싱 |
| **Frontend & QA** | 번들러 없는 ES Modules, `uv`, `Ruff`, `Mypy`, `pytest`, `node:test` | 엄격 CSP 웹 콘솔(`innerHTML` 0건), 린트·타입·AST 격리·통합 테스트 |

---

## 4. 주요 설계 선택과 트레이드오프

| 설계 선택 | 선택한 이유 | 감수한 트레이드오프 |
| :--- | :--- | :--- |
| **`ops` / `knowledge` 분리 + Transactional Outbox & `RabbitMQ` 2큐 분리** | 게시글·규정 저장 응답이 임베딩 지연을 기다리지 않도록 분리하고, 대량 색인 중에도 삭제가 `rag.index.delete` 큐에서 바로 반영되게 함 | 저장 직후 검색 반영까지 짧은 비동기 지연(최종 일관성)이 생기고 `outbox-relay`·`rag-worker` 운영 단위가 늘어남 |
| **업무 4서비스 `SQLAlchemy 2.0 Async` + 검색·체크포인터 2곳 `psycopg_pool` 예외** | ORM과 `Alembic`으로 스키마 드리프트를 잡으면서, `kiwipiepy`만 ~600MiB를 쓰는 `retrieval-service`에는 `sqlalchemy`를 올리지 않고 PG 네이티브 3채널 RRF SQL을 직접 실행함 (`AsyncPostgresSaver`도 `psycopg_pool` 필수) | DB 접근 계층이 2종으로 나뉨(CI 서브프로세스 import 격리 테스트로 누출 차단) |
| **단일 `PostgreSQL 17` + 3-Role 스키마 격리** | 로컬 16GiB RAM 환경에서 10컨테이너를 `< 6.5GiB`로 유지하면서도 도메인 최소권한 경계(`ops_api_rw`, `knowledge_rw`, `mcp_readonly`)를 강제하고 추후 DB 물리 분리 시 코드 변경을 없앰 | 물리 인스턴스를 나누기 전까지 WAL과 CPU 자원을 공유함 |
| **단일 ReAct 에이전트(`ops-chat`) + 8턴 슬라이딩 윈도우** | 별도 의도 분류 단계나 LLM 대화 요약을 두지 않아 추가 모델 왕복, 오분류, 규정 금액·수치 왜곡 위험을 줄임(원문은 체크포인터와 감사 로그에 보존) | 8턴 이전 대화는 모델 컨텍스트에서 빠지며, 스레드 간 장기 개인화 프로필은 제공하지 않음 |
| **`Redis` Lua CAS 락(120초 TTL) + `sse.py` 단일 진입점 `Langfuse` 어댑터** | 별도 락 하트비트 태스크나 노드별 수동 Span 호출 없이 비즈니스 코드를 단순하게 유지함(스트림 종료·끊김 시 즉시 락 해제, Langfuse 장애 시 무시) | 단일 턴 실행이 120초를 넘거나 서비스 간 세부 워터폴 추적이 필요해지면 TTL 갱신이나 OTel Collector 도입이 필요함 |
| **독립 `mcp-server` 이미지 + 쓰기 도구 HITL 승인** | 도구 서버가 메인 앱 코드(`app/`)와 DB 원본 테이블에 접근하지 못하도록 격리(`ops` 활성 VIEW 3종만 조회)하고, 외부 알림은 사용자 확인 후에만 전송함 | `mcp_server/` 전용 `.venv`와 JSON 로거를 별도로 유지·동기화해야 함(단위 테스트로 스키마 동등성 검증) |

---

## 5. 하이브리드 RAG 검색 검증 결과

`scripts/eval_benchmark.py`(`data/eval_golden_set.json`, 20문항 × 5버킷, Apple Silicon Docker Compose 실측)로 벡터 단독, 키워드 단독, 3채널 RRF + 리랭킹을 비교한 결과입니다.

| 검색 모드 | Hit@5 (양성 16) | MRR (양성 16) | Negative Abstention (부정 4) | MultiDocAll@5 (교차 4) | 평균 지연 (ms) |
| :--- | :---: | :---: | :---: | :---: | :---: |
| `vector` | `1.0000` | `0.9688` | `0.0%` (0/4) | `1.0000` | `66.4` |
| `lexical` | `1.0000` | `0.9688` | `0.0%` (0/4) | `1.0000` | `10.6` |
| **`hybrid_rerank`** | **`1.0000`** | **`1.0000`** | **`100.0%` (4/4)** | **`1.0000`** | `1410.7` |

단일 검색만 쓰면 조항 코드 검색(`vector`)이나 의미 질의(`lexical`)의 순위가 흔들리고, 관련 없는 질문에도 문서를 억지로 반환합니다. `hybrid_rerank`는 리랭킹 비용(~1.4초)이 드는 대신 `MRR 1.0`과 무관 질문 거절 `100%`를 달성했습니다.

---

## 6. 빠른 실행 (Quickstart) & 검증 명령

### 로컬 스택 실행

```bash
cp .env.example .env   # GEMINI_API_KEY 설정 (포트 충돌 시 POSTGRES_HOST_PORT=5433 LITELLM_HOST_PORT=4001 지정)
make setup             # 루트(.venv)와 mcp_server(.venv) 가상환경 동기화
make prepare-onnx      # .cache/infinity_onnx/{bge-m3,bge-reranker-v2-m3} INT8 ONNX 모델 준비
make up                # ONNX 캐시 확인 후 docker compose up -d --build
make seed              # 샘플 규정 10건·게시글 15건(총 25건) 시드 및 RAG 색인 완료 대기
```

- 웹 콘솔 / Swagger UI: `http://localhost:8000` · `http://localhost:8000/docs`
- 생존 · 준비 확인 · 메트릭: `http://localhost:8000/ready` · `http://localhost:8000/metrics` · `http://localhost:8001/ready` · `http://localhost:8002/ready`

### 개발 검증 명령

```bash
make lock-check        # 루트 및 mcp_server uv.lock 동기화 검사
make check             # ruff lint/format + mypy(루트 + mcp_server/.venv) + 단위 테스트 + 프론트엔드 테스트
POSTGRES_HOST_PORT=5433 LITELLM_HOST_PORT=4001 make test-int  # 통합 테스트
uv run python scripts/eval_benchmark.py                       # 하이브리드 RAG 3모드 정량 평가
```

---

## 7. 디렉터리 구조 & 관련 문서

```text
ai-agent-ops-flow/
├── app/
│   ├── shared/        # 다중 도메인 공용 계층 (contracts, runtime, http, db, broker)
│   ├── ops/           # ops 스키마 영역 — common/, api/(Vertical Slice 3계층), worker/(outbox-relay)
│   ├── knowledge/     # knowledge 스키마 영역 — common/, api/(retrieval-service), worker/(rag-worker)
│   └── static/        # 번들러 없는 ES Module 웹 콘솔 (채팅·게시글·규정·동기화)
├── mcp_server/        # 독립 Docker 이미지 · 독립 .venv MCP 도구 서버
├── migrations/        # Alembic(초기 리비전 0001_v0_1_0_initial) + runner.py 단일 부트스트랩
├── docker/            # PostgreSQL, RabbitMQ, LiteLLM 설정
├── scripts/           # ONNX 준비, 시드 적재, 하이브리드 RAG 벤치마크 CLI
├── tests/             # unit(격리·AST·규칙 포함), integration, frontend 테스트
└── docs/
    ├── architecture.md
    ├── flows.md
    ├── package-structure.md
    ├── coding-conventions.md
    ├── comment-conventions.md
    └── verification-and-review.md
```

- **[docs/architecture.md](docs/architecture.md)** — 5서비스 구성, 스키마·3-Role 권한 경계, 핵심 ADR, 보안·장애 대응 원칙
- **[docs/flows.md](docs/flows.md)** — 라우터 진입부터 서비스 분기·DB·큐·외부 연동까지의 주요 데이터 흐름
- **[docs/package-structure.md](docs/package-structure.md)** — 패키지 배치, 5서비스 import 격리, 표준 파일명별 코드 책임
- **[docs/coding-conventions.md](docs/coding-conventions.md)** — 트랜잭션 소유권, Fail-Closed·무재시도, 로깅·타입·CSP 불변식
- **[docs/comment-conventions.md](docs/comment-conventions.md)** — 대체 우선 원칙, `Why`·경계 계약, 금지 주석, 부패·충돌 해소
- **[docs/verification-and-review.md](docs/verification-and-review.md)** — 착수 전 변경 브리프, 테스트 계층, 검증 게이트, 고위험 변경 적대적 리뷰 절차
- **[AGENTS.md](AGENTS.md)** — AI 코딩 에이전트 불변 경계 및 역할별 규칙 라우팅 맵

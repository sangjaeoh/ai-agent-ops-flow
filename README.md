# ai-agent-ops-flow

![Python](https://img.shields.io/badge/Python-3.12--3.13-18181b?style=flat-square)
![FastAPI](https://img.shields.io/badge/FastAPI-0.115%2B-18181b?style=flat-square)
![LangGraph](https://img.shields.io/badge/LangGraph-1.3%2B-18181b?style=flat-square)
![FastMCP](https://img.shields.io/badge/FastMCP-4.2%2B-18181b?style=flat-square)
![PostgreSQL](https://img.shields.io/badge/PostgreSQL-17%20%7C%20pgvector%20%7C%20pg__bigm-18181b?style=flat-square)
![Docker Compose](https://img.shields.io/badge/Docker%20Compose-12%20Containers-52525b?style=flat-square)

게시판과 사내 규정 관리, AI 에이전트 채팅, 비동기 하이브리드 RAG, 독립 MCP 도구 서버를 한 스택에 묶었습니다. 임베딩과 리랭킹은 CPU에서 오프라인 ONNX로 돌아서, 외부 API 키는 `GEMINI_API_KEY` 하나만 넣으면 전체 서비스를 로컬에서 띄울 수 있습니다.

- **조회와 승인 분리**: 한 턴에 직원 DB 조회와 규정, 게시글 검색을 동시에 돌려 스트리밍으로 답합니다. 외부 웹훅 발송처럼 바깥에 영향을 주는 쓰기 작업은 사람 승인을 받아야 한 번만 실행합니다.
- **비동기 하이브리드 RAG**: 문서를 저장하면 백그라운드에서 색인합니다. 검색할 때는 의미 검색과 한국어 형태소 검색 결과를 합친 뒤 로컬 리랭커로 다시 정렬합니다.
- **독립 MCP 도구 서버**: 사내 DB 조회, 공휴일 계산, 웹훅 발송을 별도 컨테이너의 FastMCP 서버로 떼어 놓았습니다. DB는 읽기 전용 뷰 3개만 열고, 직원 조회 사번은 API 서버가 직접 넣습니다.
- **장애 격리와 관측성**: 검색이나 인프라에 장애가 나면 추측해서 답하지 않고 오류를 돌려줍니다. 전 서비스가 `X-Trace-Id`를 전파해 JSON 로그를 남기고, Prometheus `/metrics`와 선택형 Langfuse 트레이싱을 붙일 수 있습니다.

## 실행 화면 미리보기

채팅 화면에서 직원 DB와 사내 문서를 함께 찾아, 출처 링크와 리랭크 점수를 답변과 같이 보여 줍니다.

<p align="center">
  <img src="./assets/readme/console-chat-rag.png" width="100%" alt="Ops Flow 웹 콘솔 채팅 화면: MCP 잔여 연차 조회와 POL-LEAVE 규정 및 공지 RAG 근거 답변">
</p>

<details>
<summary>사람 승인 화면 보기</summary>
<br>
<p>에이전트가 외부 알림을 보내려 하면 실행을 멈추고 승인 카드를 띄웁니다. 승인 버튼을 눌러야 중복 방지 키를 붙여 한 번만 보냅니다.</p>
<p align="center">
  <img src="./assets/readme/console-chat-hitl.png" width="100%" alt="Ops Flow 웹 콘솔 HITL 승인 카드: 총무팀 웹훅 알림 발송 승인 대기 화면">
</p>
</details>

<details>
<summary>문서 동기화 대시보드 보기</summary>
<br>
<p>게시글과 규정이 AI 검색에 반영되는 현황을 5초마다 새로 불러옵니다. 최근 목록에서 해당 원문을 바로 열 수 있습니다.</p>
<p align="center">
  <img src="./assets/readme/console-sync.png" width="100%" alt="Ops Flow 웹 콘솔 동기화 상태 대시보드: 검색 반영 완료 25건과 최근 문서 반영 내역">
</p>
</details>

## 시작하기

### 사전 요구사항

- **Docker, Docker Compose**: 컨테이너 12개를 함께 띄우므로 Docker 메모리 8 GiB 이상, ONNX 모델 캐시용 디스크 몇 GB를 권장합니다.
- **Python 3.12~3.13, `uv`**: 호스트 스크립트를 돌리고 `uv workspace`와 독립 `backend/ops/mcp` 가상환경을 맞출 때 씁니다.
- **Google Gemini API 키**: [infra/litellm/litellm_config.yaml](infra/litellm/litellm_config.yaml)에 지정한 채팅 모델을 호출할 때 씁니다.
- **Node.js 22 이상**: Next.js 16 웹 콘솔(`frontend/web/`) 개발·빌드·테스트(`make test-frontend`, `make build-frontend`, `make smoke-frontend`)에 필요합니다.

### 빠른 실행

```bash
# 1. 환경 변수 파일 복사 후 .env에 GEMINI_API_KEY 입력
cp .env.example .env

# 2. 가상환경 동기화와 오프라인 ONNX INT8 모델 캐시 생성, 처음 한 번만 몇 분 소요
make setup
make prepare-onnx

# 3. 스택 기동, 준비 확인, 초기 데이터 25건 적재와 색인 대기
# (기존 볼륨이 있다면 클린 0001 베이스라인 적용을 위해 먼저 docker compose down -v 실행)
make up
curl -s http://127.0.0.1:8000/ready   # 200 응답 확인 후 다음 단계 실행
make seed
```

- 기존 `BIGSERIAL` 로컬 볼륨은 인플레이스 업그레이드를 지원하지 않으므로, 최초 갱신 시 `docker compose down -v && docker compose up -d --build`로 클린 리셋한 뒤 `make seed`를 실행하세요.
- `GEMINI_API_KEY`가 비어 있어도 `make up`, `/ready`, `make seed`까지는 통과하고 첫 채팅 요청에서 오류가 납니다. 실행 전에 `.env`에 키를 채워 두세요.
- `make prepare-onnx`는 `BAAI/bge-m3`와 `BAAI/bge-reranker-v2-m3`를 현재 CPU 아키텍처에 맞게 양자화해 `.cache/infinity_onnx/`에 저장합니다. 한 번 만들어 두면 다음부터는 오프라인으로 재사용합니다.
- `make seed`가 끝나면 브라우저에서 `http://127.0.0.1:3000`을 열면 됩니다(채팅 `/chat`, 게시글 `/posts`, 사내 규정 `/policies`, 동기화 상태 `/sync` URL 라우팅 지원). OpenAPI 문서는 `http://127.0.0.1:3000/docs` 또는 `http://127.0.0.1:8000/docs`에 있습니다.

### 동작 확인 시나리오

로컬에서 바로 테스트할 수 있게 콘솔 우상단 **사용자 계정 전환** 메뉴에서 `ops.users` 계정을 골라 전환할 수 있습니다. 서버는 선택한 `X-User-Id` 기준으로 스레드 소유권, 쓰기 승인, 사번 주입, 그리고 게시글·규정 쓰기 권한(`OPERATOR` 역할)을 검사합니다.

1. **MCP와 하이브리드 RAG 동시 질의**: 기본 사용자 김민수 `EMP-001`(`MEMBER`)으로 `"내 남은 연차 확인하고, POL-LEAVE 연차 이월 규정과 연말 집중 휴가 기간 안내를 함께 알려줘."`를 입력하면 잔여 연차 12.5일과 근거 문서 2건이 나옵니다.
2. **사람 승인 쓰기 흐름**: `"총무팀 general_affairs 채널로 연말 집중 휴가 기간 안내 웹훅 알림 보내줘."`를 입력합니다. 승인 카드가 뜨면 승인이나 거절을 눌러 재개 동작을 확인합니다. 채널 URL이 비어 있는 기본 로컬 설정에서는 외부 요청을 보내지 않고 `mock_sent`를 돌려줍니다.
3. **운영자 CRUD와 비동기 색인**: 우상단 계정 전환 메뉴에서 운영자(`OPERATOR`) 계정인 이서연 `EMP-002`로 전환합니다. 게시글이나 규정을 저장한 뒤 **동기화 상태** 탭에서 색인이 끝나는지 확인합니다.

### 로컬 엔드포인트, 설정, 종료

| 서비스 | 주소 | 주요 경로 |
| :--- | :--- | :--- |
| **Web 콘솔 & BFF (Next.js)** | `http://127.0.0.1:3000` | `/chat`, `/posts`, `/policies`, `/sync`, `/docs`, `/api/web-health` |
| **Ops API** | `http://127.0.0.1:8000` | `/api/v1/*`, `/docs`, `/health`, `/ready`, `/metrics` |
| **FastMCP 도구 서버** | `http://127.0.0.1:8001` | `/mcp`, `/health`, `/ready` |
| **내부 검색 서비스** | `http://127.0.0.1:8002` | `/v1/search`, `/v1/sync-status`, `/health`, `/ready` |
| **LiteLLM 게이트웨이** | `http://127.0.0.1:4000` | `/health/liveliness`, `/health/readiness` |
| **RabbitMQ 관리 UI** | `http://127.0.0.1:15672` | 기본 계정 `ops_flow` / `ops_flow_pass` |

전체 환경 변수와 기본값은 [.env.example](.env.example)에 주석으로 적혀 있습니다. 기본 비밀번호와 토큰은 로컬 개발용이며, `APP_ENV=production`으로 띄우면 기본값이 남았을 때 기동을 막습니다.

```bash
make down                 # 컨테이너 중지, PostgreSQL 데이터 볼륨 유지
docker compose down -v    # 컨테이너와 PostgreSQL 볼륨까지 초기화
```

<details>
<summary>자주 겪는 문제 해결</summary>
<br>

- **로컬 포트 충돌**: 호스트에서 PostgreSQL `5432`, Redis `6379`, RabbitMQ `5672`, API `8000` 포트를 이미 쓰고 있다면 `.env`의 `*_HOST_PORT` 값을 바꾼 뒤 `make up`을 실행하세요.
- **`make up`에서 ONNX 캐시 없음 오류**: `.cache/infinity_onnx/`가 없으면 기동이 막힙니다. `make prepare-onnx`를 먼저 실행하세요.
- **`make seed` 60초 타임아웃**: 첫 임베딩 워밍업 중 CPU 부하로 기본 60초를 넘길 수 있습니다. 시드는 중복 데이터를 건너뛰므로 `make seed`를 다시 실행하거나 `uv run --frozen --all-packages python tools/seed_data.py --wait --timeout 180`을 쓰세요.
- **컨테이너 상태와 로그 확인**: `docker compose ps`와 `docker compose logs -f ops-api index-worker knowledge-api`로 준비 상태와 오류 원인을 확인합니다.

</details>

## 아키텍처 요약

업무 영역 `ops`, 검색과 색인 영역 `knowledge`, 독립 도구 서버 `ops-mcp` 세 영역으로 나뉩니다. PostgreSQL 하나를 `ops`, `knowledge`, `extensions` 스키마로 쪼개고, 서비스마다 자기 스키마만 열려 있는 전용 DB Role을 붙였습니다. 외부 LLM과 로컬 임베딩, 리랭킹 호출은 모두 LiteLLM 게이트웨이 하나를 거칩니다.

실선은 실시간 요청, 점선은 비동기 색인과 외부 연동입니다. 기동할 때 한 번 돌고 끝나는 `migration` 러너와 Next.js 웹 콘솔(`web`)까지 합쳐 컨테이너 12개입니다.

```mermaid
flowchart TB
    Client["Browser (:3000)"]

    subgraph Web["Web · Next.js 16 Standalone"]
        WEB["web :3000<br/>App Router + Nonce CSP + BFF Proxy"]
    end

    subgraph Ops["Ops · ops_api_rw"]
        API["ops-api :8000<br/>FastAPI + 5-Node LangGraph"]
        Relay["outbox-publisher<br/>Outbox Publisher"]
    end

    subgraph Knowledge["Knowledge · knowledge_rw"]
        Retrieval["knowledge-api :8002<br/>Hybrid RRF + Rerank"]
        Worker["index-worker<br/>Chunking + Kiwi + Embed"]
    end

    subgraph Tool["MCP · mcp_readonly"]
        MCP["ops-mcp :8001<br/>FastMCP Standalone"]
    end

    subgraph Gateway["AI Gateway & Local ML"]
        LiteLLM["litellm :4000<br/>LLM / ML Gateway"]
        Infinity["infinity :7997<br/>Offline ONNX bge-m3 + reranker"]
    end

    subgraph Infra["Core Infrastructure"]
        PG[("postgres :5432<br/>ops / knowledge / extensions")]
        Redis[("redis :6379<br/>Thread Lock + Gateway")]
        RMQ[("rabbitmq :5672<br/>upsert / delete / retry / dlq")]
    end

    Gemini["Gemini API<br/>External LLM"]
    Webhook["Webhook Target<br/>or Local Mock"]

    Client -->|"HTML / REST / SSE"| WEB
    WEB -->|"Allowlist HTTP / SSE"| API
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

### 핵심 데이터 흐름

1. **비동기 색인**: `ops-api`가 게시글이나 규정과 `ops.domain_outbox`를 한 트랜잭션에 저장 → `outbox-publisher`가 RabbitMQ `upsert`나 `delete` 큐로 발행 → `index-worker`가 청킹, Kiwi 형태소 분석, 임베딩 후 `knowledge.rag_chunks` 갱신
2. **병렬 읽기 채팅**: `ops-api`가 스레드 소유권 확인과 Redis 분산 락 획득 → 5노드 LangGraph가 `knowledge-api` 검색과 `ops-mcp` 조회를 병렬 호출 → 근거 문서와 답변 토큰 SSE 스트리밍
3. **쓰기 도구 사람 승인**: 쓰기 도구를 부르면 체크포인트 저장 후 중단하고 락 해제 → `/api/v1/chat/resume`에서 소유권과 대기 승인 ID 재확인 → `ops-mcp`가 허용 채널을 확인한 뒤 SHA-256 `X-Idempotency-Key`로 외부 HTTP 1회 발송

### 서비스와 코드 경로

| 서비스 | 포트 | 소스 경로 | 역할 | DB 권한 |
| :--- | :--- | :--- | :--- | :--- |
| **`web`** | `3000` | `frontend/web/` | Next.js 16 App Router 웹 콘솔, Nonce CSP, BFF 프록시 | — |
| **`ops-api`** | `8000` | `backend/ops/api/` | CRUD, 5노드 LangGraph SSE, `/metrics` | `ops_api_rw` |
| **`outbox-publisher`** | — | `backend/ops/outbox-publisher/` | Outbox 폴링과 RabbitMQ 발행 | `ops_api_rw` |
| **`index-worker`** | — | `backend/knowledge/index-worker/` | `upsert`와 `delete` 큐 소비, 청킹, Kiwi 분석, 임베딩 | `knowledge_rw` |
| **`knowledge-api`** | `8002` | `backend/knowledge/api/` | 2채널 하이브리드 RRF 검색과 리랭킹 | `knowledge_rw` |
| **`ops-mcp`** | `8001` | `backend/ops/mcp/` | 독립 이미지와 `.venv`, 사내 조회와 웹훅 발송 | `mcp_readonly` |
| **`migration`** | — | `db/migrations/` | 1회성 Alembic, 체크포인터, 3-Role 권한 초기화 | 슈퍼유저 |

공용 계약과 DB, 브로커 유틸은 `backend/shared/`에 두고 도메인 간 직접 import는 금지합니다. 인프라는 PostgreSQL 17, Redis 7.4, RabbitMQ 3.13, LiteLLM, Infinity 5개(`infra/`)이고, 상세 패키지 구조는 [docs/package-structure.md](docs/package-structure.md)에 있습니다.

### 에이전트 도구 구성

| 도구 | 구분 | 실행 서비스 | 역할 |
| :--- | :--- | :--- | :--- |
| `search_workspace_knowledge` | 읽기 | `knowledge-api` | 벡터와 Kiwi 전문 검색 2채널 RRF 병합과 리랭킹 |
| `get_employee_profile` | 읽기 | `ops-mcp` | 직원 프로필 조회, 사번은 LLM 인자 대신 API 서버가 직접 주입 |
| `get_board_stats` | 읽기 | `ops-mcp` | 기간별, 분류별 게시글 통계와 최근 제목 집계 |
| `list_active_policies` | 읽기 | `ops-mcp` | 현재 활성 사내 규정 목록 조회 |
| `get_kr_holidays_and_workdays` | 읽기 | `ops-mcp` | 한국 공휴일과 영업일 계산, 외부 API 장애 시 로컬 폴백 |
| `send_team_webhook` | **쓰기, 승인 필요** | `ops-mcp` | 허용 채널 검증 후 리다이렉트 차단 상태로 외부 HTTP POST 1회 발송 |

### 핵심 설계와 보안 원칙

- **DB 최소 권한과 프롬프트 격리**: 3-Role로 스키마 접근을 나누고 MCP는 `ops.v_*` 읽기 전용 뷰 3개만 조회합니다. 검색 결과는 `<untrusted_retrieved_data>` 태그로 감싸 시스템 지시문과 분리합니다.
- **스레드 소유권과 웹훅 보호**: 락 전후로 스레드 소유권을 두 번 확인해 타인 접근을 막고, 웹훅은 허용 채널 목록 검증, 리다이렉트 차단, 멱등키, 앱 계층 무재시도로 보호합니다.
- **Fail-Closed 장애 격리와 정상 종료**: 검색이나 로컬 ML에 장애가 나면 추측해서 답하지 않고 오류를 돌려줍니다. Langfuse가 죽어도 채팅 응답은 그대로 나가고, `SIGTERM`을 받으면 새 채팅만 막은 채 열려 있는 SSE 연결이 끝날 때까지 기다렸다 종료합니다.
- **운영 기동 차단**: `APP_ENV=production`에서 기본 시크릿, 평문 무인증 Redis, 값이 들어 있는 `DEFAULT_USER_ID`, `ALLOW_EVAL_SEARCH_MODE=true`, HTTPS가 아닌 웹훅 설정이 남아 있으면 서비스가 뜨지 않고 바로 종료됩니다.

ADR 7건의 상세 근거와 장애 모드별 복구 표는 [docs/architecture.md](docs/architecture.md)에, 전체 라우트와 도구 실행 흐름은 [docs/flows.md](docs/flows.md)에 정리했습니다.

## 테스트와 RAG 품질 평가

테스트 전 `make setup`으로 `uv workspace`와 독립 `backend/ops/mcp/.venv` 가상환경을 동기화하세요.

```bash
# 락파일(Python + Web), 린트, 포맷, strict Mypy, 단위 테스트, OpenAPI/TS 정합, ESLint, Vitest
make lock-check && make check

# Next.js standalone 프로덕션 빌드 및 실전 서버 스모크 검증(보안 헤더, Nonce CSP, SSE 무버퍼/중단)
make build-frontend && make smoke-frontend

# 인프라 3종을 띄운 뒤 DB 권한, 분산 락, Outbox, 승인 흐름, SSRF 차단 통합 테스트 실행, GEMINI_API_KEY 불필요
docker compose up -d --build --wait postgres redis rabbitmq
make test-int
```

통합 테스트는 `ops_flow_test` DB를 따로 써서 로컬 개발 데이터를 건드리지 않습니다. 기존 볼륨에 `ops_flow_test`가 없다면 `docker compose down -v`로 비운 뒤 다시 띄우세요.

스택을 띄우고 `make seed`까지 마친 뒤 5개 유형 20문항 골든셋 [data/eval_golden_set.json](data/eval_golden_set.json)으로 로컬 `knowledge-api`의 `vector`, `lexical`, `hybrid_rerank` 모드를 비교합니다. 외부 LLM은 호출하지 않으며 `.env`의 `ALLOW_EVAL_SEARCH_MODE=true`가 필요합니다.

```bash
uv run --frozen --all-packages python tools/eval_benchmark.py
```

통과 기준은 `hybrid_rerank`가 단일 `vector` 이상, `Hit@5 >= 0.80`, `MRR >= 0.70`, 답변 불가 질의 거절률 `>= 80%`입니다. 테스트 계층, CI 구성, 적대적 리뷰 규약은 [docs/verification-and-review.md](docs/verification-and-review.md)를 참고하세요.

## 정본 문서 안내

| 문서 | 다루는 내용 |
| :--- | :--- |
| [docs/architecture.md](docs/architecture.md) | 6개 서비스 구성, 3-Role 스키마 경계, ADR 7건, 보안과 장애 격리 기준 |
| [docs/flows.md](docs/flows.md) | 전체 API 라우트, 백그라운드 워커, MCP 도구 5종의 단계별 실행 흐름 |
| [docs/package-structure.md](docs/package-structure.md) | 도메인과 프로세스 격리 원칙, 표준 파일별 책임, 새 기능 추가 절차 |
| [docs/coding-conventions.md](docs/coding-conventions.md) | 트랜잭션 소유권, Fail-Closed와 무재시도, 구조화 로깅, 타입과 CSP 규칙 |
| [docs/comment-conventions.md](docs/comment-conventions.md) | 주석과 Docstring 작성 기준, 코드와 문서 동기화 원칙 |
| [docs/verification-and-review.md](docs/verification-and-review.md) | 착수 전 변경 브리프, 3계층 테스트 원칙, 고위험 변경 적대적 리뷰 절차 |
| [AGENTS.md](AGENTS.md) | AI 코딩 에이전트 불변 경계와 문서 라우팅 맵 |

# ai-agent-ops-flow

[![Version 0.1.0](https://img.shields.io/badge/version-0.1.0-0969DA)](pyproject.toml)
[![Python 3.12](https://img.shields.io/badge/python-3.12-3776AB?logo=python&logoColor=white)](pyproject.toml)

사내 게시판, 규정, 연차 조회, 팀 알림 같은 내부 업무를 처리하는 AI 에이전트 백엔드입니다.
채팅 LLM은 Gemini API를 쓰고, 임베딩과 리랭킹은 로컬 ONNX 모델로 돌립니다. ONNX 모델을 최초 한 번 준비해 두면 Docker Compose로 웹 콘솔과 전체 백엔드 스택을 로컬에서 바로 띄울 수 있습니다.

## 주요 기능

- **사내 규정과 공지 검색**: 질문에 맞는 규정과 게시글을 찾아 출처 링크와 함께 답합니다. 근거가 부족하면 추측해서 답하지 않습니다.
- **내부 데이터 조회와 승인 기반 알림**: 직원 연차, 게시판 통계, 규정 목록, 공휴일은 바로 조회하고, 외부 팀 웹훅 알림은 사용자가 내용을 확인하고 승인해야 보냅니다.
- **문서 변경 자동 색인**: 게시글이나 규정을 저장하면 백그라운드에서 검색 인덱스를 갱신합니다. 삭제된 문서는 별도 큐에서 우선 비활성화합니다.
- **운영 웹 콘솔**: 채팅, 게시글, 사내 규정, 검색 동기화 상태 4개 화면을 번들러 없는 ES Modules로 구성했습니다.

## 실행 화면

질문 한 번에 사내 직원 도구로 본인 잔여 연차 `12.5일`을 조회하고, 휴가 규정 `POL-LEAVE`와 연말 휴가 공지를 함께 찾아 출처 링크와 같이 답합니다.

![직원 연차 조회와 사내 규정 공지 교차 인용 채팅 화면](assets/readme/console-chat-rag.png)

외부 팀 웹훅을 보내는 요청이 들어오면 에이전트가 실행을 잠시 멈추고 수신 채널과 본문을 확인하는 승인 카드를 띄웁니다. 승인하거나 거절하기 전까지 채팅 입력창은 잠깁니다.

![외부 웹훅 발송 전 승인 대기 카드와 입력창 잠금 화면](assets/readme/console-chat-hitl.png)

<details>
<summary>RAG 동기화 상태 화면 보기</summary>

![문서 25건 검색 반영 완료 상태를 보여주는 동기화 대시보드 화면](assets/readme/console-sync.png)

</details>

## 아키텍처

애플리케이션을 `Ops`, `Knowledge`, `MCP` 세 영역으로 나누고, 단일 PostgreSQL 17 안에서 스키마와 DB Role 3개를 분리했습니다.

```mermaid
flowchart LR
    Client["웹 콘솔 / API 클라이언트"]

    subgraph Ops["Ops · ops_api_rw"]
        API["api :8000\nFastAPI · LangGraph"]
        Relay["outbox-relay\nOutbox Publisher"]
    end

    subgraph Knowledge["Knowledge · knowledge_rw"]
        Worker["rag-worker\nkiwipiepy · Chunking · UPSERT"]
        Retrieval["retrieval-service :8002\n3채널 검색 + 리랭킹"]
    end

    subgraph Tool["MCP · mcp_readonly"]
        MCP["mcp-server :8001\nFastMCP · ops VIEW 전용"]
    end

    subgraph Infra["AI Gateway & Infrastructure"]
        LiteLLM["litellm :4000\nLLM / ML 게이트웨이"]
        Gemini["External Gemini API\nops-chat · 폴백"]
        Infinity["infinity 내부 :7997\nbge-m3 · bge-reranker ONNX"]
        PG[("postgres :5432\nops · knowledge · pgvector · pg_bigm")]
        Redis[("redis :6379\nDB0 스레드 락 · DB1 게이트웨이 상태")]
        RMQ[("rabbitmq :5672\nupsert · delete 큐")]
    end

    Client -->|"HTTP / SSE"| API
    API --> PG
    API --> Redis
    API --> LiteLLM
    API -->|"Bearer"| Retrieval
    API -->|"Bearer /mcp"| MCP

    Relay --> PG
    Relay --> RMQ
    RMQ --> Worker
    Worker --> LiteLLM
    Worker --> PG

    Retrieval --> LiteLLM
    Retrieval --> PG
    MCP --> PG
    LiteLLM --> Gemini
    LiteLLM --> Redis
    LiteLLM --> Infinity
```

문서를 저장하면 `api`가 원본 테이블과 `ops.domain_outbox`를 한 트랜잭션에 커밋하고 즉시 응답합니다. 이후 `outbox-relay`가 RabbitMQ로 이벤트를 발행하고 `rag-worker`가 `knowledge.rag_chunks`를 갱신합니다.
채팅 요청은 `api`가 Redis 스레드 락을 잡은 뒤 LangGraph 에이전트를 실행합니다. 사내 문서 검색은 `retrieval-service`가, 직원·게시판·규정·공휴일·웹훅 5종 도구는 독립 컨테이너 `mcp-server`가 맡습니다. 모델 호출은 모두 `LiteLLM` 한 곳을 거치는데, 채팅 LLM만 폴백 모델로 자동 전환하고 임베딩과 리랭킹은 별도 `Infinity` 컨테이너에 분리해 앱 컨테이너에 무거운 ML 라이브러리를 싣지 않습니다. 전 서비스는 `X-Trace-Id`로 JSON 로그와 Prometheus 메트릭을 남기며, 채팅 에이전트 트레이싱은 `Langfuse v5`를 선택적으로 연동합니다.

> 라우터와 워커별 상세 분기, 락, 오류 응답은 [docs/flows.md](docs/flows.md)에 있습니다.

### 핵심 기술 선정 이유

| 영역 | 선택 기술 | 선정 이유 |
| :--- | :--- | :--- |
| DB와 검색 | PostgreSQL 17, `pgvector`, `pg_bigm` | 별도 벡터 DB를 늘리지 않고 단일 DB에서 스키마·Role 격리와 3채널 검색을 함께 운영합니다. |
| 비동기 큐 | Transactional Outbox, RabbitMQ | DB 커밋과 메시지 발행 간 유실을 막고, 생성·수정과 삭제를 독립 큐로 분리해 처리합니다. |
| 에이전트 제어 | LangGraph | 체크포인트 기반 `interrupt()`로 외부 알림 발송 직전에 실행을 멈추고 사용자 승인을 기다립니다. |
| 모델 게이트웨이 | LiteLLM Proxy | 채팅 LLM `ops-chat`의 폴백과 1회 재시도를 게이트웨이로 몰아 앱 코드의 모델 의존을 없앴습니다. |
| 로컬 ML 서빙 | Infinity, INT8 ONNX `bge-m3` / `bge-reranker-v2-m3` | `torch`와 `onnxruntime`을 앱 컨테이너에서 분리하고, 4 GiB CPU 컨테이너에 두 모델을 함께 적재합니다. |
| 도구 격리 | FastMCP 독립 Docker 이미지와 `.venv` | 도구 서버의 코드와 의존성을 메인 앱에서 분리하고, DB는 읽기 전용 VIEW Role로 제한합니다. |
| 관측성과 트레이싱 | `structlog`, Prometheus, `Langfuse v5` | 전 서비스에 `X-Trace-Id` JSON 로그와 `/metrics`를 통일하고, `Langfuse`는 채팅 SSE 진입점 한 곳에만 격리해 미설정이나 장애 시에도 응답을 막지 않습니다. |

## 핵심 문제 해결과 설계 선택

### 1. 쓰기 응답과 검색 색인 분리, 삭제 우선 처리

저장 API 안에서 임베딩까지 동기로 호출하면 ML 서버 지연이 곧바로 쓰기 장애로 이어집니다. 반대로 단일 비동기 큐만 쓰면 대량 재색인 작업 뒤에 삭제 이벤트가 밀려 삭제된 문서가 검색 결과에 남습니다.

`api`는 원본 테이블과 `ops.domain_outbox`만 한 트랜잭션에 저장하고 바로 응답합니다. `outbox-relay`는 동시 폴링 충돌을 막는 `SKIP LOCKED`로 이벤트를 꺼내 생성·수정은 `rag.index.upsert`, 삭제는 `rag.index.delete` 큐로 나눠 보냅니다. `rag-worker`는 수정 큐 `prefetch=1`, 삭제 큐 `prefetch=8`로 채널을 분리해 대량 색인 중에도 삭제를 먼저 처리하며, 문서 버전과 작업 우선순위를 비교해 늦게 도착한 구버전 이벤트를 걸러냅니다. 저장 직후 검색 반영까지 짧은 비동기 지연이 생깁니다.

### 2. 단일 DB에서 도메인 권한과 코드 격리

로컬 메모리 제약 때문에 PostgreSQL 인스턴스를 하나만 쓰면 다른 도메인 테이블에 잘못 접근하거나 도구 서버의 무거운 쿼리가 업무 DB에 부담을 줄 수 있습니다.

단일 PostgreSQL 17 안에서 `ops`와 `knowledge` 스키마를 나누고 `ops_api_rw`, `knowledge_rw`, `mcp_readonly` 세 Role에 최소 권한만 줬습니다. `public`과 마이그레이션 메타 테이블 `ops.alembic_version` 권한은 모두 회수했습니다. `mcp-server`는 `mcp_readonly` Role로 읽기 전용 VIEW 3종만 조회하며, 10초 쿼리 타임아웃과 작은 커넥션 풀로 부하 확산을 제한합니다. 코드와 의존성 경계는 별도 Docker 이미지, 독립 `.venv`, CI 서브프로세스 import 격리 테스트로 지킵니다. 물리 DB를 나누기 전까지는 WAL과 CPU 자원을 공유합니다.

### 3. 조항 코드 검색 누락과 근거 없는 답변 방지

벡터 검색만 쓰면 `POL-EXPENSE 제2조 2항` 같은 정확한 코드 질의가 밀리고, 키워드 검색만 쓰면 표현이 달라진 의미 질의를 놓칩니다. 두 방식 모두 사내 문서에 없는 질문에도 비슷한 청크를 억지로 붙여 없는 답을 지어내는 문제가 있었습니다.

`pgvector` 벡터 검색, `kiwipiepy` 형태소 전문검색, `pg_bigm` 부분일치 결과를 순위 결합 방식인 RRF로 합친 뒤 로컬 ONNX `bge-reranker-v2-m3`로 다시 정렬했습니다. 리랭커 점수가 `0.35` 미만이거나 검색 서버가 응답하지 않으면 답변을 만들지 않고 근거 부족이나 검색 장애로 안내합니다.

아래 표는 프로덕션 일반화 성능이 아니라, 시드 문서 25건과 평가 질문 20개 `data/eval_golden_set.json`을 Apple Silicon 로컬 환경에서 비교한 회귀 검증 결과입니다. 관련 질문 16개와 사내 문서에 없는 질문 4개로 나눴으며, `lexical` 단독 모드는 점수 컷오프를 두지 않아 무관 질문 거절률이 `0.0%`로 나타납니다.

| 검색 모드 | Hit@5 | MRR | 무관 질문 거절 | 평균 지연 |
| :--- | :---: | :---: | :---: | :---: |
| `vector` | `0.9375` | `0.8646` | `0.0%` (0/4) | `56.6 ms` |
| `lexical` | `1.0000` | `0.9062` | `0.0%` (0/4) | `126.0 ms` |
| **`hybrid_rerank`** | **`1.0000`** | **`1.0000`** | **`100.0%` (4/4)** | `1718.3 ms` |

<details>
<summary>5개 버킷별 상세 결과 보기</summary>

각 버킷은 4문항씩이며, 관련 질문 4개 버킷은 `MRR / Hit@5` 기준입니다.

| 버킷 | `vector` | `lexical` | `hybrid_rerank` |
| :--- | :---: | :---: | :---: |
| 조항 코드 검색 (`exact_clause_code`) | `0.583` / `0.75` | `1.000` / `1.00` | **`1.000` / `1.00`** |
| 한국어 형태소와 오타 (`korean_2gram_typo`) | `1.000` / `1.00` | `1.000` / `1.00` | **`1.000` / `1.00`** |
| 순수 의미 질의 (`pure_semantic`) | `0.875` / `1.00` | `0.750` / `1.00` | **`1.000` / `1.00`** |
| 다중 문서 교차 (`multi_doc_cross`) | `1.000` / `1.00` | `0.875` / `1.00` | **`1.000` / `1.00`** |
| 무관 질문 거절 (`negative_unanswerable`) | `0.0%` (0/4) | `0.0%` (0/4) | **`100.0%` (4/4)** |

</details>

로컬 CPU에서 ONNX 리랭킹을 돌리기 때문에 총 평균 지연이 약 `1.72초`로 단일 검색보다 약 `1.6초` 늘어납니다. 동시 요청이 많은 운영 환경에서는 GPU 추론 노드나 리랭커 레플리카 분리가 필요합니다.

### 4. 외부 도구 호출 방어와 동시 요청 제어

에이전트가 외부 알림을 임의로 보내거나 프롬프트 인젝션에 속아 타인 사번과 임의 URL을 넘길 위험이 있습니다. 같은 대화 스레드에 요청이 겹치면 체크포인트 상태가 꼬이고, 긴 대화를 LLM으로 요약하면 규정 금액이나 숫자가 틀어질 수 있습니다.

- **외부 웹훅과 인젝션 방어**: 웹훅 발송 전 `LangGraph interrupt()` 승인을 강제하고, 허용 채널 목록, 리다이렉트 차단, SHA-256 `X-Idempotency-Key`로 SSRF와 중복 발송을 막습니다. 직원 조회 사번은 모델 인자를 믿지 않고 서버가 `user_id`를 직접 넣으며, 검색 결과는 `<untrusted_retrieved_data>` 태그로 감싸 지시문과 분리합니다.
- **스레드 동시성과 소유권 검증**: 같은 스레드에 요청이 겹치면 TTL 120초 Redis 분산 락으로 뒤늦은 요청을 `409`로 거절합니다. 신규 스레드 선점 경합을 막기 위해 채팅 스트림 진입 시 락 전후로 `user_id` 소유권을 확인하고, 승인 재개 시에는 대기 승인 ID를 다시 검증합니다. 모델 컨텍스트는 규정 수치 왜곡을 피하려고 요약 대신 최근 8턴 원문만 넘기고, 전체 대화는 체크포인터와 감사 로그에 남깁니다.

> 로컬 데모는 `X-User-Id` 헤더로 사용자를 식별하므로 운영 배포 시 OIDC나 인증 프록시 연동이 필요합니다. 전체 아키텍처 결정 기록 5건과 장애 모드별 격리 원칙은 [docs/architecture.md](docs/architecture.md)에 있습니다.

## 로컬 실행과 검증

### 사전 요구사항

- Docker와 Docker Compose: 상시 컨테이너 10개 기동 시 Apple Silicon 기준 약 `5.1 GiB`를 사용하므로 Docker 메모리 `8 GiB` 이상을 권장합니다.
- Python 3.12, `uv`, Node.js 22 이상이 필요합니다. Node.js는 프론트엔드 테스트에만 씁니다.
- 채팅 LLM 호출용 `GEMINI_API_KEY`가 필요합니다. `LANGFUSE_PUBLIC_KEY`와 `LANGFUSE_SECRET_KEY`는 선택 사항이며 비워 두면 트레이싱 없이 동작합니다.

### 실행 단계

```bash
cp .env.example .env   # GEMINI_API_KEY 설정. 포트 충돌 시 POSTGRES_HOST_PORT, LITELLM_HOST_PORT 조정
make setup             # 루트와 mcp_server 가상환경 동기화
make prepare-onnx      # .cache/infinity_onnx/ 모델 다운로드 및 INT8 ONNX 변환, 최초 1회 필수
make up                # 상시 컨테이너 10개와 초기 DB 마이그레이션 기동
make seed              # 샘플 직원 10명, 규정 10건, 게시글 15건 적재 및 색인 대기
```

- 웹 콘솔과 API 문서: `http://localhost:8000`, `http://localhost:8000/docs`
- 헬스와 메트릭: `http://localhost:8000/ready`, `http://localhost:8000/metrics`, `http://localhost:8001/ready`, `http://localhost:8002/ready`
- 웹 콘솔은 기본 `읽기 전용` 모드이며, 게시글과 규정 쓰기는 상단 잠금 버튼에 `ADMIN_API_KEY` 기본값 `dev-admin-key`를 입력해 켭니다. 기본 `.env.example`의 웹훅 URL은 비어 있어 승인 시 외부 전송 대신 `mock_sent`로 동작합니다.
- 종료는 `make down`, DB 볼륨 초기화는 `docker compose down -v`입니다.

> [!IMPORTANT]
> `APP_ENV=production`에서는 기본 시크릿·DB·MQ 비밀번호 교체, Redis 인증 설정, `DEFAULT_USER_ID` 비우기, `ALLOW_EVAL_SEARCH_MODE=false`, `https://` 웹훅 URL 설정을 모두 마쳐야 서비스가 기동됩니다.

### 검증과 평가 명령

```bash
make lock-check && make check            # make setup 선행 필요. lockfile, ruff, mypy, 단위·프론트엔드 테스트
make test-int                            # postgres(ops_flow_test), redis, rabbitmq 기동 필요. live_llm·infra_chaos 제외
uv run python scripts/eval_benchmark.py  # make up, make seed 완료 및 ALLOW_EVAL_SEARCH_MODE=true 필요
```

## 저장소 구조와 문서

```text
ai-agent-ops-flow/
├── app/
│   ├── shared/        # 공통 모듈
│   ├── ops/           # ops 스키마 영역: api, outbox-relay
│   ├── knowledge/     # knowledge 스키마 영역: retrieval-service, rag-worker
│   └── static/        # ES Modules 웹 콘솔
├── mcp_server/        # 독립 Docker 이미지와 .venv로 격리된 MCP 서버
├── migrations/        # Alembic DB 마이그레이션과 부트스트랩 러너
├── data/              # 시드 데이터와 RAG 회귀 평가 질문셋
├── docker/            # PostgreSQL, RabbitMQ, LiteLLM 설정
├── scripts/           # ONNX 준비, 시드 적재, Hybrid RAG 평가 CLI
├── tests/             # unit, integration, frontend 테스트
├── assets/readme/     # 웹 콘솔 실행 화면 스크린샷
└── docs/              # 아키텍처, 실행 흐름, 개발 규칙 문서
```

| 문서 | 다루는 내용 |
| :--- | :--- |
| [docs/architecture.md](docs/architecture.md) | 5서비스 구성, 스키마와 3-Role 경계, 아키텍처 결정 기록 5건, 보안과 장애 격리 |
| [docs/flows.md](docs/flows.md) | 엔드포인트, 워커, MCP 도구별 실행과 오류 흐름 |
| [docs/package-structure.md](docs/package-structure.md) | 패키지 배치와 서비스 간 import 격리 규칙 |
| [docs/coding-conventions.md](docs/coding-conventions.md) | 트랜잭션 소유권, Fail-Closed, 로깅, 타입, CSP 규칙 |
| [docs/comment-conventions.md](docs/comment-conventions.md) | 주석 작성 기준과 코드-문서 동기화 |
| [docs/verification-and-review.md](docs/verification-and-review.md) | 테스트 계층, 검증 게이트, 리뷰 절차 |
| [AGENTS.md](AGENTS.md) | 코딩 에이전트 작업 경계와 문서 안내 |

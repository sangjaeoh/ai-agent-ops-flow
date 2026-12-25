# 패키지 배치 및 파일 책임 규칙 (`docs/package-structure.md`)

> 멀티모듈 모노레포에서 패키지를 어디에 두고, 어떤 표준 파일명을 쓰며, 각 파일에 어떤 코드를 배치해야 하는지 정의합니다.

---

## 1. 최상위 패키지 구조와 경계

| 패키지 경로 | `pyproject` / `import` 명 | 역할 | 의존성 경계 원칙 |
| :--- | :--- | :--- | :--- |
| `backend/shared/` | `shared` / `shared` | 다중 도메인 공용 커널 (`contracts/`, `db/`, `http/`, `broker/`, `runtime/`) | 2개 이상 도메인이 공용하고 프로세스 격리를 해치지 않는 모듈만 배치. `extras`(`[http]`, `[broker]`, `[pg-pool]`)로 선택 의존성 분리. 도메인 및 `ops_mcp`·`db_migrations` 역참조 금지 |
| `backend/ops/common/` | `ops-common` / `ops_common` | `ops` 도메인 공용 설정과 순수 ORM (`models/outbox.py` · `models/entities.py` 분리) | `OpsBase`·`DomainOutbox`와 업무 ORM 8종을 분리해 `ops_outbox_publisher`가 `entities.py`를 import하지 않도록 차단. `ops_api`·`ops_outbox_publisher`·웹·에이전트·브로커 프레임워크 import 금지 |
| `backend/ops/api/` | `ops-api` / `ops_api` | Ops HTTP API, 5노드 LangGraph, SSE, `/metrics` | 진입점(`main.py`, `server.py`), 공통 커널(`core/`), 순수 공유 도메인 리프(`domain/identity.py`), 외부 어댑터(`infra/`), 기능 슬라이스(`<slice>/`) 배치. `ops_outbox_publisher`·`knowledge_*`·`ops_mcp` import 금지 |
| `backend/ops/outbox-publisher/` | `ops-outbox-publisher` / `ops_outbox_publisher` | Outbox 폴링 → RabbitMQ 발행 워커 | `ops_common.models.outbox`와 `shared[broker]`만 의존. `ops_api`, `ops_common.models.entities`, 웹·LLM·ML 패키지 물리 배제 |
| `backend/ops/mcp/` | `ops-mcp` / `ops_mcp` | 독립 FastMCP 도구 서버 *(workspace exclude)* | 독립 `uv.lock`·독립 `.venv`·독립 `Dockerfile` 유지. 워크스페이스 패키지(`shared`, `ops_*`, `knowledge_*`, `db_migrations`) 일체 import 금지 |
| `backend/knowledge/common/` | `knowledge-common` / `knowledge_common` | Knowledge 공용 ORM(`halfvec`), Kiwi 토크나이저, LiteLLM ML 클라이언트 | `config.py`, `models.py`, `ml_client.py`, `tokenizer.py`만 배치. `knowledge_api`·`knowledge_index_worker`·`ops_*`·웹·에이전트·브로커 import 금지(`sqlalchemy`는 `models.py`에만 허용) |
| `backend/knowledge/api/` | `knowledge-api` / `knowledge_api` | 2채널 하이브리드 RRF 검색 + Cross-Encoder 리랭킹 API | 진입점(`main.py`), `core/`, 기능 슬라이스(`search/`, `sync/`, `system/`) 배치. `knowledge_index_worker`·`ops_*`·`aio_pika`·`langgraph` import 금지 |
| `backend/knowledge/index-worker/` | `knowledge-index-worker` / `knowledge_index_worker` | RabbitMQ 소비 → 청킹·형태소·임베딩 색인 워커 | `knowledge_common` + `shared[broker]`만 의존. `knowledge_api`, `ops_*`, 웹 프레임워크·HTTP 공용 계층 import 금지 |
| `db/migrations/` | `db-migrations` / `db_migrations` | 1회성 Alembic 스키마·LangGraph 체크포인터·3-Role GRANT 러너 | `alembic.ini` 동거(`script_location = db_migrations:.`). `ops_common` + `shared`만 의존하며 `ops_api`·`knowledge_*` 역의존 0건. 확정 리비전(`0001_v0_1_0_initial.py`) 무수정 유지 |
| `frontend/web/` | `ai-agent-ops-flow-web` | Next.js 16 App Router 웹 콘솔 + BFF 프록시 | 독립 Node 22 이미지·단방향 계층(`app/` → `features/` → `components/patterns/` → `components/ui/` · `providers/` · `hooks/` → `lib/`). `features/*` 간 교차 import 및 클라이언트 서버모듈 import 금지 |
| `infra/` | — | 멀티타깃 `docker/python.Dockerfile`, `postgres/`, `rabbitmq/`, `litellm/` | 인프라 설정과 컨테이너 빌드 레시피 전용 |
| `tools/` | — | 운영·시드·벤치마크·OpenAPI 추출·ONNX 준비 CLI | 수동/운영 스크립트 전용. 런타임 패키지·Docker 이미지에서 제외 |
| `tests/` | — | 크로스 도메인 통합·전역 AST 격리·일관성·계약 테스트 | 전역 가드레일(`tests/unit/`)과 E2E 통합(`tests/integration/`). 단일 패키지 단위 테스트는 각 `backend/.../tests/`에 배치 |

- **0바이트 `__init__.py`**: 모든 Python 패키지 `__init__.py`는 0바이트를 유지하며, 배럴 re-export 없이 `src/<고유플랫명>/` 구체 모듈 경로로 직접 import합니다.

---

## 2. 도메인 · 프로세스 격리 원칙

- **도메인 간 0-의존**: `ops_*` 패키지와 `knowledge_*` 패키지는 어떤 방향으로도 상호 import하지 않고, 공용 계약·유틸만 `shared`로 승격합니다.
- **물리적 패키지 의존성 격리**:
  - **API 서비스 (`ops-api`, `knowledge-api`)**: 워커·타 도메인 및 불필요한 브로커·마이그레이션·로컬 ML 런타임을 의존하지 않습니다.
  - **백그라운드 워커 (`outbox-publisher`, `index-worker`)**: API·웹 프레임워크·HTTP 공용 계층·에이전트·마이그레이션을 의존하지 않습니다. `outbox-publisher`는 `ops_common.models.entities` import까지 AST·프로세스 검사로 차단합니다.
  - **마이그레이션 러너 (`db-migrations`)**: `ops_common` + `shared` + `alembic` + `langgraph-checkpoint-postgres`만 의존해 웹·ML·브로커를 배제합니다.
  - **독립 MCP 서버 (`ops-mcp`)**: `uv workspace`에서 제외하고 자체 `uv.lock`과 독립 빌드 컨텍스트를 유지합니다.
- **공식 예외 원칙**: 위 격리와 표준 접근 방식을 벗어나는 예외는 [`architecture.md`](architecture.md)에 ADR 근거가 기록된 공식 예외만 인정합니다. 새 예외가 필요하면 ADR 근거와 자동 격리·동등성 테스트를 함께 추가합니다.

---

## 3. 표준 파일명과 파일별 코드 책임

### HTTP API 서비스 (`backend/<domain>/api/src/<domain>_api/`)
기능 슬라이스(`<slice>/`) 간 직접 import는 금지하며, 모든 슬라이스는 아래 표준 파일 역할을 따릅니다.

| 표준 경로 / 파일명 | 위치해야 할 코드 | 금지 사항 |
| :--- | :--- | :--- |
| `main.py` *(및 `server.py`)* | 앱 생성, 미들웨어·예외 핸들러·라우터 조립 (Composition Root) | 비즈니스 규칙, DB 쿼리 |
| `domain/` *(순수 리프, `ops_api`)* | API 다중 슬라이스가 공용하는 행위자 값 객체(`CurrentUser`, `ActorRole`, `UserStatus`, `EmploymentStatus`) | `core/`·`infra/`·기능 슬라이스·`fastapi`·`pydantic`·워커 import |
| `core/` | 앱 수명주기, DI, 인증, 전역 예외 매핑, 메트릭 등 도메인 공통 커널 | 기능 슬라이스·`infra/` 의존 *(조립 루트·전역 예외 매핑 제외)* |
| `infra/` | 외부 LLM, 분산 락, 내부 HTTP 클라이언트, 관측 도구 어댑터 | HTTP 라우팅, 도메인 트랜잭션 제어 |
| `<slice>/router.py` | HTTP 경로, 스키마 바인딩, DI 연결, 서비스 호출 | 비즈니스 규칙, DB 쿼리, 트랜잭션 제어 |
| `<slice>/service.py` | 도메인 규칙, 트랜잭션 경계, 아웃박스 발행, 외부 I/O 조율, 도메인 예외 | 직접 SQL 작성, 웹 프레임워크·라우터·`core.dependencies` 의존 *(스트리밍 오케스트레이터 제외)* |
| `<slice>/repository.py` | DB 조회·저장 쿼리 전용 | `begin`/`commit`/`rollback`, 이벤트 조립, HTTP·`schemas` 의존 |
| `<slice>/schemas.py` | 입출력 DTO 및 필드 검증 | DB·ORM·웹 프레임워크 의존 |

### 공용 도메인 모델 (`backend/<domain>/common/src/<domain>_common/`)
- `ops_common/models/outbox.py`: `OpsBase`, `OPS_NAMING_CONVENTION`, `DomainOutbox` (`ops_api`·`ops_outbox_publisher`·`db_migrations` 공유)
- `ops_common/models/entities.py`: 업무 테이블 8종 순수 SQLAlchemy ORM (`ops_api`·`db_migrations` 공유, `ops_outbox_publisher` 금지)
- `knowledge_common/models.py`: `KnowledgeBase`, `SourceDocument`, `RagChunk` (`knowledge_api`·`knowledge_index_worker` 공유)

### 백그라운드 워커 (`backend/ops/outbox-publisher/`, `backend/knowledge/index-worker/`)
- `main.py`: 설정 로드, 로깅·시그널 처리, 리소스 기동·종료
- `service.py`: 소비·폴링 루프, 백오프, 트랜잭션 경계, 처리 흐름 조율
- `repository.py`: DB 조회·갱신 쿼리 전용 *(트랜잭션 제어 금지)*

### 독립 MCP 도구 서버 (`backend/ops/mcp/src/ops_mcp/`)
- `server.py`: 서버 조립, 인증 설정, 생존·준비 확인 라우트
- `core/`: 독립 설정, DB 엔진, 로거, 수명주기, 읽기 전용 VIEW 메타데이터
- `tools/`: 순수 도구 구현(RDB 조회 / 외부 연동 분리)과 MCP 도구 등록 어댑터 분리 *(DB 조회는 읽기 전용 VIEW만 허용)*

### 프론트엔드 (`frontend/web/`)
- **`src/app/`**: App Router 경로(`/chat`, `/posts`, `/policies`, `/sync`), 운영 오류 경계(`global-error`, `error`, `loading`, `not-found`), BFF Route Handlers(`/api/v1/*`, `/ready`, `/docs`, `/openapi.json`, `/api/web-health`)
- **`src/proxy.ts`**: 요청별 16바이트 난수 Nonce CSP 발급 미들웨어
- **`src/features/`**: 도메인 슬라이스(`chat/`, `posts/`, `policies/`, `sync/`) *(다른 `features/` 슬라이스 직접 import 금지)*
- **`src/components/patterns/` & `src/components/ui/`**: 5종 합성 쉘(`ConsoleShell`, `MasterDetailShell`, `DocumentArticle`, `DetailPaneHeader`/`EditorFooter`, `PaginationBar`)과 shadcn/ui 프리미티브(`ConfirmDialog`, `MarkdownView` 등)
- **`src/providers/` & `src/hooks/`**: 4종 Provider(`QueryProvider`, `ConfirmDialogProvider`, `NavigationGuardProvider`, `ConsoleSessionProvider`) 및 공통 훅(`useUrlListParams`, `useZodForm`, `useDraftPersistence`)
- **`src/lib/`**: OpenAPI 자동 생성 타입(`api/schema.d.ts`)·`openapi-fetch` 클라이언트·TanStack Query `queryOptions` 팩토리·Zod v4 스키마·SSE/Markdown 파서·서버 전용 `bff-proxy.ts`·`env.server.ts`

---

## 4. 신규 슬라이스 · 도메인 · 도구 확장 원칙

- **새 API 슬라이스**: 0바이트 `__init__.py`와 표준 파일(`router`/`service`/`repository`/`schemas`)을 분리하고, 새 테이블은 도메인 `common` ORM과 신규 마이그레이션 리비전(`db/migrations/src/db_migrations/versions/`)에 등록하며 Composition Root와 아키텍처 격리·계약 테스트의 기대 목록을 동기화합니다.
- **새 MCP 도구 / 도메인 MCP**: DB 조회는 읽기 전용 VIEW 경유 + 권한·마이그레이션 제외 목록 정합을 유지하며, 쓰기(상태 변경·외부 발신) 도구는 사용자 승인(HITL) 목록과 서버 컨텍스트 주입 어댑터에 등록합니다. `backend/knowledge/mcp/` 추가 시 `backend/ops/mcp/`와 동일한 독립 `uv.lock`·`Dockerfile` 패턴을 적용하고 루트 `pyproject.toml` `exclude`에 등록합니다.
- **흐름 문서 동기화**: 새 도메인 흐름이나 라우터·서비스의 주요 분기가 바뀌면 같은 변경에서 [`flows.md`](flows.md)도 함께 갱신합니다.

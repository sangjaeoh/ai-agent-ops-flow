# 패키지 배치 및 파일 책임 규칙

---

## 1. 최상위 패키지 구조

| 경로 | 패키지 / `import` 명 | 역할 | 허용 의존 |
| :--- | :--- | :--- | :--- |
| `backend/shared/` | `shared` / `shared` | 다중 도메인 공용 커널: `contracts`, `db`, `http`, `broker`, `runtime` | 2개 이상 도메인이 쓰는 모듈만 배치. `http`, `broker`, `pg-pool` extras로 선택 의존 분리 |
| `backend/ops/common/` | `ops-common` / `ops_common` | `ops` 설정과 `models/outbox.py`, `models/entities.py` 순수 ORM | `shared`만 의존 |
| `backend/ops/api/` | `ops-api` / `ops_api` | Ops HTTP API, 5노드 LangGraph, SSE, `/metrics` | `shared[http,pg-pool]`, `ops-common`, LangGraph, Redis, Langfuse |
| `backend/ops/outbox-publisher/` | `ops-outbox-publisher` / `ops_outbox_publisher` | Outbox 폴링과 RabbitMQ 발행 워커 | `shared[broker]`, `ops_common.models.outbox` 전용 |
| `backend/ops/mcp/` | `ops-mcp` / `ops_mcp` | 독립 FastMCP 도구 서버, 워크스페이스 제외 | 독립 `uv.lock`, `.venv`, `Dockerfile`. 워크스페이스 패키지 import 금지 |
| `backend/knowledge/common/` | `knowledge-common` / `knowledge_common` | Knowledge `halfvec` ORM, Kiwi 토크나이저, LiteLLM ML 클라이언트 | `shared`, `pgvector`, `kiwipiepy`, `httpx`. `sqlalchemy`는 `models.py`만 허용 |
| `backend/knowledge/api/` | `knowledge-api` / `knowledge_api` | 2채널 하이브리드 RRF 검색과 Cross-Encoder 리랭킹 API | `shared[http]`, `knowledge-common` |
| `backend/knowledge/index-worker/` | `knowledge-index-worker` / `knowledge_index_worker` | RabbitMQ 소비, 청킹, 형태소 분석, 임베딩 색인 워커 | `shared[broker]`, `knowledge-common` |
| `db/migrations/` | `db-migrations` / `db_migrations` | 1회성 Alembic, 체크포인터, 3-Role GRANT 러너. `alembic.ini` 동거 | `shared`, `ops-common`, `alembic`, `langgraph-checkpoint-postgres`. 확정 리비전 `0001_v0_1_0_initial.py` 무수정 |
| `frontend/web/` | `ai-agent-ops-flow-web` | Next.js 16 App Router 웹 콘솔과 BFF 프록시 | 독립 Node 22 이미지. 단방향 계층 유지, `features/*` 교차 import와 클라이언트 서버모듈 import 금지 |
| `infra/` | — | 멀티타깃 `docker/python.Dockerfile`, Postgres, RabbitMQ, LiteLLM 설정 | 인프라 설정과 빌드 레시피 전용 |
| `tools/` | — | 시드, 벤치마크, OpenAPI 추출, ONNX 준비 CLI | 운영 스크립트 전용, 런타임 이미지 제외 |
| `tests/` | — | `integration/` 크로스 도메인 E2E와 `unit/` 전역 AST·일관성 가드레일 | 단일 패키지 단위 테스트는 각 `backend/.../tests/`에 배치 |

모든 Python 패키지의 `__init__.py`는 0바이트를 유지합니다. 배럴 re-export 없이 `src/<패키지명>/` 아래 구체 모듈 경로로 직접 import합니다.

---

## 2. 도메인 · 프로세스 격리 원칙

- **도메인 간 0-의존**: `ops_*`와 `knowledge_*`는 서로 import할 수 없습니다. 공용 계약이나 유틸만 `shared`로 올리며, `shared`와 각 `common`은 상위 앱, 워커, `db_migrations`를 역참조하지 않습니다.
- **API 서비스**: `ops-api`와 `knowledge-api`는 워커, 타 도메인, `aio_pika`, 마이그레이션을 의존하지 않습니다. `ops-api`는 `kiwipiepy`와 `pgvector`도 쓰지 않습니다.
- **워커**: `outbox-publisher`와 `index-worker`는 API, `fastapi`/`uvicorn`, HTTP 공용 계층, 에이전트, 마이그레이션을 의존하지 않습니다. `outbox-publisher`는 `ops_common.models.entities`도 import할 수 없습니다.
- **마이그레이션**: `db-migrations`는 `ops_api`, `knowledge_*`, 웹, ML, 브로커, Redis에 의존하지 않습니다.
- **독립 MCP**: `ops-mcp`는 `uv workspace`에서 빼고 자체 락파일과 빌드 컨텍스트를 유지합니다.
- **공식 예외**: 위 격리를 벗어나는 예외는 [`architecture.md`](architecture.md)에 ADR이 적힌 항목만 인정합니다. 새 예외가 필요하면 ADR과 자동 격리 테스트를 함께 추가합니다.

---

## 3. 표준 파일명과 책임

### HTTP API — `backend/<domain>/api/src/<domain>_api/`
기능 슬라이스 `<slice>/`끼리 직접 import할 수 없습니다. 모든 슬라이스는 아래 파일 역할을 따릅니다.

| 경로 / 파일명 | 들어갈 코드 | 금지 사항 |
| :--- | :--- | :--- |
| `main.py`, `server.py` | 앱 생성, 미들웨어·예외 핸들러·라우터 조립 | 비즈니스 규칙, DB 쿼리 |
| `domain/` | `ops_api` 다중 슬라이스가 공유하는 순수 행위자 값 객체: `CurrentUser`, `ActorRole`, `UserStatus`, `EmploymentStatus` | `core/`, `infra/`, 슬라이스, `fastapi`, `pydantic`, 워커 import |
| `core/` | 앱 수명주기, DI, 인증, 전역 예외 매핑, 메트릭 등 도메인 공통 커널 | 기능 슬라이스·`infra/` 의존. 조립 루트와 전역 예외 매핑만 예외 |
| `infra/` | 외부 LLM, 분산 락, 내부 HTTP 클라이언트, 관측 어댑터 | HTTP 라우팅, 도메인 트랜잭션 제어 |
| `<slice>/router.py` | HTTP 경로, 스키마 바인딩, DI 연결, 서비스 호출 | 비즈니스 규칙, DB 쿼리, 트랜잭션 제어 |
| `<slice>/service.py` | 도메인 규칙, 트랜잭션 경계, 아웃박스 발행, 외부 I/O 조율, 도메인 예외 | 직접 SQL 작성, 웹 프레임워크·라우터·`core.dependencies` 의존. 스트리밍 오케스트레이터만 예외 |
| `<slice>/repository.py` | DB 조회·저장 쿼리 전용 | `begin`/`commit`/`rollback`, 이벤트 조립, HTTP·`schemas` 의존 |
| `<slice>/schemas.py` | 입출력 DTO와 필드 검증 | DB, ORM, 웹 프레임워크 의존 |

### 공용 도메인 모델 — `backend/<domain>/common/src/<domain>_common/`
- `ops_common/models/outbox.py`: `OpsBase`, `OPS_NAMING_CONVENTION`, `DomainOutbox`. `ops_api`, `ops_outbox_publisher`, `db_migrations`가 공유합니다.
- `ops_common/models/entities.py`: 업무 테이블 8종 순수 SQLAlchemy ORM. `ops_api`와 `db_migrations`만 쓰며 `ops_outbox_publisher`는 접근 금지입니다.
- `knowledge_common/models.py`: `KnowledgeBase`, `SourceDocument`, `RagChunk`. `knowledge_api`와 `knowledge_index_worker`가 공유합니다.

### 백그라운드 워커 — `backend/ops/outbox-publisher/`, `backend/knowledge/index-worker/`
- `main.py`: 설정 로드, 로깅·시그널 처리, 리소스 기동과 종료.
- `service.py`: 소비·폴링 루프, 백오프, 트랜잭션 경계, 처리 흐름 조율.
- `repository.py`: DB 조회·갱신 쿼리 전용. 트랜잭션 제어는 금지합니다.
- `chunker.py`: `index-worker`의 문서 청킹 순수 도메인 규칙.

### 독립 MCP 서버 — `backend/ops/mcp/src/ops_mcp/`
- `server.py`: 서버 조립, 인증 설정, 생존·준비 확인 라우트.
- `core/`: 독립 설정, DB 엔진, 로거, 수명주기, 읽기 전용 뷰 메타데이터.
- `tools/`: 순수 도구 구현 `rdb.py`, `external.py`와 MCP 등록 어댑터 `registry.py`를 분리합니다. DB 조회는 읽기 전용 뷰만 허용합니다.

### 프론트엔드 — `frontend/web/`
의존 방향은 `app/` → `features/` → `components/patterns/` → `providers/` → `components/ui/`, `hooks/` → `lib/` 한 방향만 허용합니다. `components/ui/`와 `hooks/`는 서로 참조하지 않습니다.

- `src/app/`: `/chat`, `/posts`, `/policies`, `/sync` 경로, `global-error`/`error`/`loading`/`not-found` 오류 경계, `/api/v1/*`·`/ready`·`/docs`·`/openapi.json`·`/api/web-health` BFF Route Handlers.
- `src/proxy.ts`: 요청마다 16바이트 난수 Nonce CSP를 발급하는 미들웨어.
- `src/features/`: `chat/`, `posts/`, `policies/`, `sync/` 도메인 슬라이스. 슬라이스 간 직접 import는 금지합니다.
- `src/components/patterns/`와 `src/components/ui/`: `ConsoleShell`, `MasterDetailShell`, `DocumentArticle`, `DetailPaneHeader`/`EditorFooter`, `PaginationBar` 합성 쉘 5종과 shadcn/ui 프리미티브.
- `src/providers/`와 `src/hooks/`: `QueryProvider`, `ConfirmDialogProvider`, `NavigationGuardProvider`, `ConsoleSessionProvider` Provider 4종과 `useUrlListParams`, `useZodForm`, `useDraftPersistence` 공통 훅.
- `src/lib/`: `api/schema.d.ts` OpenAPI 자동 생성 타입, `openapi-fetch` 클라이언트, TanStack Query 팩토리, Zod v4 스키마, SSE/Markdown 파서, 서버 전용 `bff-proxy.ts`와 `env.server.ts`.

---

## 4. 확장 원칙

- **새 API 슬라이스**: 0바이트 `__init__.py`와 `router`/`service`/`repository`/`schemas` 파일을 만들고, 새 테이블은 도메인 `common` ORM과 `db/migrations/src/db_migrations/versions/` 신규 리비전에 등록합니다. Composition Root, 격리 테스트, 계약 테스트도 같이 맞춥니다.
- **새 MCP 도구와 도메인 MCP**: DB 조회는 읽기 전용 뷰를 거치고 권한과 마이그레이션 제외 목록을 맞춥니다. 쓰기 도구는 HITL 승인 목록과 서버 컨텍스트 주입 어댑터에 등록합니다. `backend/knowledge/mcp/`를 추가할 때는 `backend/ops/mcp/`처럼 독립 `uv.lock`·`Dockerfile`을 두고 루트 `pyproject.toml`의 `exclude`에 넣습니다.
- **프론트엔드 확장**: `frontend/admin/`에 착수할 때 `frontend/package.json` Node 워크스페이스와 공용 `packages/{ui, api-client}`로 승격합니다. 이때 각 앱의 `next.config.ts`에서 `outputFileTracingRoot`와 `transpilePackages`를 설정하고, Tailwind v4 `@source`, standalone `server.js` 경로, `check-lockfile.mjs`도 함께 갱신합니다.
- **흐름 문서 동기화**: 새 도메인 흐름이나 라우터·서비스 주요 분기를 바꾸면 같은 변경에서 [`flows.md`](flows.md)도 갱신합니다.

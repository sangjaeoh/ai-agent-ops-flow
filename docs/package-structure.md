# 패키지 배치 및 파일 책임 규칙 (`docs/package-structure.md`)

> 패키지를 어디에 두고, 어떤 표준 파일명을 쓰며, 각 파일에 어떤 코드를 배치해야 하는지 정의합니다.

---

## 1. 최상위 패키지 구조와 경계

| 패키지 경로 | 역할 | 의존성 경계 원칙 |
| :--- | :--- | :--- |
| `app/shared/` | 다중 도메인 공용 계층 (`ids.py`, 계약, DB·브로커·로깅 유틸) | 2개 이상 도메인이 공용하고 프로세스 격리를 해치지 않는 모듈만 배치. 도메인(`app.<domain>`) 및 `mcp_server` 역참조 금지 |
| `app/<domain>/common/` | 단일 도메인 내 API·워커 진짜 공용 계층 | `ops`는 `config.py`·`models.py`(`OpsBase`, `DomainOutbox`), `knowledge`는 `config.py`·`models.py`(`KnowledgeBase`, `SourceDocument`, `RagChunk`)·`ml_client.py`·`tokenizer.py`만 배치. API 전용 모델과 `api`·`worker` 및 웹·에이전트·브로커 프레임워크 import 금지(`knowledge/common`의 `sqlalchemy`는 `models.py`에만 허용) |
| `app/<domain>/api/` | 도메인 HTTP API 서비스 | 진입점, 공통 커널(`core/`), 순수 공유 도메인 리프(`domain/`), 외부 어댑터(`infra/`), 기능 슬라이스(`<slice>/`) 배치. `worker` import 금지 |
| `app/<domain>/worker/` | 도메인 백그라운드 워커 | 비동기 소비·폴링·색인 워커 배치. `api`, 웹 프레임워크, HTTP 공용 계층 import 금지 |
| `web/` | Next.js 16 App Router 웹 콘솔 + BFF 프록시 | 독립 Node 22 이미지·단방향 계층(`app/` → `features/` → `components/patterns/` → `components/ui/` · `providers/` · `hooks/` → `lib/`). `features/*` 간 교차 import 및 클라이언트 서버모듈 import 금지 |
| `mcp_server/` | 독립 MCP 도구 서버 | 독립 가상환경·독립 빌드 유지. `app.*` 일체 import 금지 |
| `migrations/` | 스키마 마이그레이션·부트스트랩 | 스키마 리비전과 권한 초기화 배치. 기존 확정 리비전 수정 금지, 변경 시 새 리비전 추가 |
| `scripts/` | 운영·시드·평가 CLI | 수동/운영 스크립트 전용. 런타임 패키지에서 import 금지 |
| `tests/` | Python 자동화 테스트 | `unit/`, `integration/`로 계층 분리 (프론트엔드 Vitest·standalone 스모크 테스트는 `web/tests/`에 배치) |

- **0바이트 `__init__.py`**: 모든 패키지 `__init__.py`는 0바이트를 유지하며, 배럴 re-export 없이 구체 모듈 경로로 직접 import합니다.

---

## 2. 도메인 · 프로세스 격리 원칙

- **도메인 간 비의존**: 서로 다른 도메인(`app/<domain>`)끼리는 직접 import하지 않고, 공용 계약·유틸만 `app/shared/`로 승격합니다.
- **실행 계층별 의존성 최소화**:
  - **API 서비스**: 워커·타 도메인 및 불필요한 브로커·마이그레이션·로컬 ML 런타임을 로드하지 않습니다.
  - **백그라운드 워커**: API·웹 프레임워크·HTTP 공용 계층·에이전트·마이그레이션을 로드하지 않습니다. `app/ops/common/`에 API 전용 모델을 두지 않아 `outbox-relay`의 `app.ops.api` 차단 격리가 자동 유지됩니다.
  - **독립 MCP 서버**: `app.*` 전체와 에이전트·벡터·마이그레이션을 로드하지 않습니다.
- **공식 예외 원칙**: 위 격리와 표준 접근 방식을 벗어나는 예외는 [`architecture.md`](architecture.md)에 ADR 근거가 기록된 공식 예외만 인정합니다. 새 예외가 필요하면 ADR 근거와 자동 격리·동등성 테스트를 함께 추가합니다.

---

## 3. 표준 파일명과 파일별 코드 책임

### HTTP API 서비스 (`app/<domain>/api/`)
기능 슬라이스(`<slice>/`) 간 직접 import는 금지하며, 모든 슬라이스는 아래 표준 파일 역할을 따릅니다.

| 표준 경로 / 파일명 | 위치해야 할 코드 | 금지 사항 |
| :--- | :--- | :--- |
| `main.py` *(또는 진입 서버)* | 앱 생성, 미들웨어·예외 핸들러·라우터 조립 (Composition Root) | 비즈니스 규칙, DB 쿼리 |
| `domain/` *(순수 리프)* | API 다중 슬라이스가 공용하는 기준 ORM(`Department`, `Employee`, `User`)과 행위자 값 객체(`CurrentUser`, `ActorRole`, `UserStatus`, `EmploymentStatus`) | `core/`·`infra/`·기능 슬라이스·`fastapi`·`pydantic`·`worker` import |
| `core/` | 앱 수명주기, DI, 인증, 전역 예외 매핑, 메트릭 등 도메인 공통 커널 | 기능 슬라이스·`infra/` 의존 *(조립 루트·전역 예외 매핑 제외)* |
| `infra/` | 외부 LLM, 분산 락, 내부 HTTP 클라이언트, 관측 도구 어댑터 | HTTP 라우팅, 도메인 트랜잭션 제어 |
| `<slice>/router.py` | HTTP 경로, 스키마 바인딩, DI 연결, 서비스 호출 | 비즈니스 규칙, DB 쿼리, 트랜잭션 제어 |
| `<slice>/service.py` | 도메인 규칙, 트랜잭션 경계, 아웃박스 발행, 외부 I/O 조율, 도메인 예외 | 직접 SQL 작성, 웹 프레임워크·라우터·`core.dependencies` 의존 *(스트리밍 오케스트레이터 제외)* |
| `<slice>/repository.py` | DB 조회·저장 쿼리 전용 | `begin`/`commit`/`rollback`, 이벤트 조립, HTTP·`schemas` 의존 |
| `<slice>/schemas.py` | 입출력 DTO 및 필드 검증 | DB·ORM·웹 프레임워크 의존 |
| `<slice>/models.py` | 슬라이스 전용 ORM 테이블 모델 정의 (`directory/`처럼 `domain/` 모델만 조회하는 슬라이스는 생략 가능) | HTTP·DTO·브로커 의존 |

### 백그라운드 워커 (`app/<domain>/worker/`)
- `main.py`: 설정 로드, 로깅·시그널 처리, 리소스 기동·종료
- `service.py`: 소비·폴링 루프, 백오프, 트랜잭션 경계, 처리 흐름 조율
- `repository.py`: DB 조회·갱신 쿼리 전용 *(트랜잭션 제어 금지)*

### MCP 도구 서버 (`mcp_server/`)
- `server.py`: 서버 조립, 인증 설정, 생존·준비 확인 라우트
- `core/`: 독립 설정, DB 엔진, 로거, 수명주기, 읽기 전용 VIEW 메타데이터
- `tools/`: 순수 도구 구현(RDB 조회 / 외부 연동 분리)과 MCP 도구 등록 어댑터 분리 *(DB 조회는 읽기 전용 VIEW만 허용)*

### 프론트엔드 (`web/`)
- **`src/app/`**: App Router 경로(`/chat`, `/posts`, `/policies`, `/sync`), 운영 오류 경계(`global-error`, `error`, `loading`, `not-found`), BFF Route Handlers(`/api/v1/*`, `/ready`, `/docs`, `/openapi.json`, `/api/web-health`)
- **`src/proxy.ts`**: 요청별 16바이트 난수 Nonce CSP 발급 미들웨어
- **`src/features/`**: 도메인 슬라이스(`chat/`, `posts/`, `policies/`, `sync/`) *(다른 `features/` 슬라이스 직접 import 금지)*
- **`src/components/patterns/` & `src/components/ui/`**: 5종 합성 쉘(`ConsoleShell`, `MasterDetailShell`, `DocumentArticle`, `DetailPaneHeader`/`EditorFooter`, `PaginationBar`)과 shadcn/ui 프리미티브(`ConfirmDialog`, `MarkdownView` 등)
- **`src/providers/` & `src/hooks/`**: 4종 Provider(`QueryProvider`, `ConfirmDialogProvider`, `NavigationGuardProvider`, `ConsoleSessionProvider`) 및 공통 훅(`useUrlListParams`, `useZodForm`, `useDraftPersistence`)
- **`src/lib/`**: OpenAPI 자동 생성 타입(`api/schema.d.ts`)·`openapi-fetch` 클라이언트·TanStack Query `queryOptions` 팩토리·Zod v4 스키마·SSE/Markdown 파서·서버 전용 `bff-proxy.ts`·`env.server.ts`

---

## 4. 신규 슬라이스 · 도구 확장 원칙

- **새 API 슬라이스**: 0바이트 `__init__.py`와 표준 파일(`router`/`service`/`repository`/`schemas`, 필요 시 `models`)을 분리하고, 다중 슬라이스 공용 기준 테이블은 `domain/` 순수 리프 패키지에 배치합니다. 새 테이블은 신규 마이그레이션 리비전과 함께 등록하며 Composition Root와 아키텍처 격리·계약 테스트의 기대 목록을 동기화합니다.
- **새 MCP 도구**: DB 조회는 읽기 전용 VIEW 경유 + 권한·마이그레이션 제외 목록 정합을 유지하며, 쓰기(상태 변경·외부 발신) 도구는 사용자 승인(HITL) 목록과 서버 컨텍스트 주입 어댑터에 등록합니다.
- **흐름 문서 동기화**: 새 도메인 흐름이나 라우터·서비스의 주요 분기가 바뀌면 같은 변경에서 [`flows.md`](flows.md)도 함께 갱신합니다.

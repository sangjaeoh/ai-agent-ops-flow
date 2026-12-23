# `ai-agent-ops-flow` 팀 엔지니어링 규칙 (`CONTRIBUTING.md`)

> 신규 합류자가 **5분 안에 읽고 바로 따르는 실무 규칙 정본**입니다.
> 아키텍처 배경과 ADR 상세 이력은 [`docs/architecture.md`](docs/architecture.md), 계약·DDL·게이트 실측은 [`docs/implementation-plan.md`](docs/implementation-plan.md)를 참고하세요.

---

## 1. 5분 온보딩 & 로컬 실행·검증 게이트

이 저장소는 루트 앱(`.venv`)과 독립 MCP 서버(`mcp_server/.venv`) **2개의 독립 가상환경**을 사용합니다.

```bash
cp .env.example .env            # GEMINI_API_KEY 등 설정 (포트 충돌 시 호스트 포트 지정)
make setup                      # 루트(.venv) + mcp_server(.venv) 동시 동기화
make check                      # lint + format-check + typecheck + test-unit + test-frontend
make lock-check                 # 루트 및 mcp_server/uv.lock 동기화 검증
POSTGRES_HOST_PORT=5433 LITELLM_HOST_PORT=4001 make test-int  # 기본 통합 테스트
```

- 전체 컨테이너 스택 실행은 `make prepare-onnx && make up && make seed` 순서로 진행합니다.
- 모든 Python 도구(`pytest`, `ruff`, `mypy`)는 시스템 Python 대신 `uv run` 또는 `make` 타깃으로 실행합니다.

---

## 2. 패키지 경계 · 5서비스 Import 격리 · `app/shared/` 승격 기준

### 최상위 디렉터리 배치
- `app/`: 런타임 4서비스(`ops/api`, `ops/worker`, `knowledge/api`, `knowledge/worker`) + `shared/` + 정적 콘솔(`static/`).
- `mcp_server/`: **완전 독립 빌드·독립 `.venv`·독립 Docker 이미지** (`app.*` import 절대 금지).
- `migrations/`: `python -m migrations.runner` 단일 부트스트랩 진입점 (`OpsBase` 기반 Alembic).
- `scripts/`: 온보딩·시드·ONNX 준비·RAG 벤치마크 CLI (`T201` `print()` 예외 허용, 런타임 코드에서 import 금지).
- `tests/`: `unit/`(단위·AST·격리 프로브), `integration/`(실 DB·컨테이너), `frontend/`(Node ES 모듈 검증).

### 5서비스 + 보조 트리 Import 격리 매트릭스 (`tests/unit/test_import_isolation.py` 자동 강제)

| 실행 단위 | 고유 진입/패키지 | 금지 모듈 (`test_import_isolation.py`) |
| :--- | :--- | :--- |
| **`api`** (`ops`) | `app.ops.api.*`, `app.ops.common.*` | `kiwipiepy`, `aio_pika`, `alembic`, `pgvector`, `torch`, `onnxruntime`, `app.ops.worker`, `app.knowledge` |
| **`outbox-relay`** | `app.ops.worker.*`, `app.ops.common.*` | `fastapi`, `httpx`, `langgraph`, `alembic`, `pgvector`, `kiwipiepy`, `app.ops.api`, `app.knowledge`, `app.shared.http` |
| **`retrieval-service`** | `app.knowledge.api.*`, `app.knowledge.common.*` | `sqlalchemy`, `alembic`, `langchain_core`, `langgraph`, `app.ops`, `app.knowledge.worker` |
| **`rag-worker`** | `app.knowledge.worker.*`, `app.knowledge.common.*` | `fastapi`, `langgraph`, `langchain_core`, `alembic`, `torch`, `onnxruntime`, `app.ops`, `app.knowledge.api`, `app.shared.http` |
| **`mcp-server`** | `mcp_server.*` | `app.shared`, `app.ops`, `app.knowledge`, `pgvector`, `langgraph`, `alembic` |
| **`migrations/` · `scripts/`** | `migrations.*` / `scripts.*` | `migrations`는 ORM(`OpsBase`)·`shared.runtime`만 참조, `scripts`는 앱 런타임에서 import 금지 |

### `app/shared/` 승격 기준 vs `common/` vs `core/` vs `infra/`
- **`app/shared/`**: **2개 이상 최상위/도메인 경계(`ops` + `knowledge` 등)가 공용**하고, 프레임워크·프로세스 격리를 깨지 않는 모듈만 승격합니다 (`contracts/`, `runtime/`, `http/`, `db/`, `broker/`). 역방향(`app.ops`, `app.knowledge`, `mcp_server`) import는 금지됩니다.
- **`app/<domain>/common/`**: 같은 도메인 내 `api`와 `worker`가 함께 쓰는 설정·모델·클라이언트만 배치합니다 (`api`, `worker`, `fastapi`, `langgraph`, `aio_pika` 및 `knowledge/common`의 `sqlalchemy` import 금지).
- **`<domain>/api/core/`**: FastAPI 수명주기·DI·인증·예외 매핑·지표·Outbox 공통 유틸.
- **`<domain>/api/infra/`**: Redis 락, LiteLLM, MCP/Retrieval HTTP 클라이언트, Langfuse 등 외부 시스템 어댑터.

### 전 레포 `__init__.py` 0바이트 불변식
- `app/`, `mcp_server/`, `migrations/`, `scripts/` 아래 모든 `__init__.py`는 **반드시 0바이트**여야 합니다.
- 패키지 `__init__.py`에 배럴 re-export나 초기화 코드를 두지 말고, 항상 구체 모듈 경로로 직접 import합니다.

---

## 3. "왜 여긴 다르지?" 공식 설계 FAQ 5선

1. **`ops/api`에는 `server.py` + `main.py`가 있고 `knowledge/api`에는 `main.py`만 있는 이유**
   - `api`는 PID 1에서 `SIGTERM` 수신 시 `/ready`를 `503`으로 전환하고 최대 60초 SSE 드레인을 수행하는 `DrainingUvicornServer`(`73s < 90s`)가 필요해 `server.py`를 분리했습니다.
   - `retrieval-service`는 `14.5s` 요청 타임아웃 기반 단명 HTTP 서비스(`timeout_graceful_shutdown=16`)라 `main.py` 단일 진입으로 충분합니다.
2. **`knowledge/worker/models.py`가 `common/`이 아니라 `worker/`에 있는 이유**
   - `retrieval-service`(`knowledge/api`)는 768MiB 메모리 제한 하에 순수 PG 네이티브 RRF SQL을 실행하며 `sqlalchemy` 미로드를 강제합니다.
   - SQLAlchemy ORM(`KnowledgeBase`)을 `rag-worker` 전용으로 격리하기 위해 `worker/models.py`에 배치했습니다.
3. **`app/ops/api/employees/models.py`만 있고 `router`/`service`가 없는 이유**
   - 직원 프로필 조회는 `mcp-server`가 `ops.v_employee_ops_profile` VIEW로만 읽고 REST CRUD를 제공하지 않습니다.
   - 다만 `migrations/env.py`의 `OpsBase.metadata`와 `alembic check` 스키마 드리프트 검증을 위해 ORM 모델 슬라이스만 유지합니다.
4. **`ChatService`는 클래스(`dependencies.py`, `StreamingResponse`, `ApiError`)인데 `posts`/`policies`/`rag`/`sync`는 함수형인 이유**
   - `ChatService`는 `OpsRuntime`의 다수 협업 객체(Graph, Checkpointer, `ThreadLock`, `ModelRouter`, `session_factory`)를 묶어 스트림 전체 수명주기를 조율하고 IDOR·드레인 검증 후 `LockReleasingStreamingResponse`를 반환하는 특수 오케스트레이터입니다.
   - 나머지 CRUD/검색 슬라이스는 요청당 무상태 함수형 서비스로 단순성과 예측 가능성을 유지합니다.
5. **계약 고정·보존 심볼(`OptionalOpsSessionFactoryDep`, 기존 도구 에러 JSON 키)**
   - `app/ops/api/core/dependencies.py`의 `get_optional_ops_session_factory` / `OptionalOpsSessionFactoryDep`는 [`docs/architecture.md`](docs/architecture.md)와의 정합 보존을 위해 삭제하지 않고 유지합니다.
   - 기존 MCP/에이전트 도구의 JSON 에러 키(`"message"`, `"detail"`, `"error"`) 및 HTTP `{"code", "detail"}` 페이로드는 호환성 계약으로 고정(변경 금지)하며, 신규 MCP 도구는 `"error"` 키 사용을 권장합니다.

---

## 4. 새 기능 슬라이스 추가 체크리스트

- **Case A — `app/ops/api/<slice>/` 추가**
  - `__init__.py`를 0바이트로 생성하고 `router.py`, `service.py`, `repository.py`, `schemas.py`, `models.py` 3계층으로 구성합니다.
  - 모델은 `OpsBase`를 상속하고 `migrations/env.py`에 import 등록 후 `alembic revision`으로 새 리비전을 생성합니다(`0001_v4_0_baseline.py` 수정 금지).
  - `app/ops/api/main.py`에 라우터를 등록하고 `tests/unit/test_import_isolation.py`의 `EXPECTED_*` 목록(슬라이스·라우터·리포지토리·Ops 테이블)을 동기화합니다.
- **Case B — `app/knowledge/api/<slice>/` 추가**
  - `__init__.py`를 0바이트로 두고 `sqlalchemy`/`alembic` import를 금지합니다.
  - `KnowledgePoolDep`(`psycopg_pool.AsyncConnectionPool[Any]`)를 주입받아 트랜잭션 내 `SET LOCAL statement_timeout = '3s'`를 강제합니다.
  - 공유 DTO는 `app/shared/contracts/`에 두고 `require_internal_token`으로 보호한 뒤 `app/knowledge/api/main.py`와 `test_import_isolation.py`의 `EXPECTED_*` 목록에 등록합니다.
- **Case C — `mcp_server/tools/` 도구 추가**
  - `app.*` import를 금지하고, DB 조회는 `ops.v_*` VIEW(`mcp_server/core/views.py`) + `migrations/runner.py` `GRANT SELECT` + `migrations/env.py` `EXCLUDED_OPS_TABLES`를 3-way 동기화합니다.
  - 순수 비즈니스 로직(`rdb.py`/`external.py` — `fastmcp`/`starlette` import 금지)과 MCP 어댑터(`registry.py`)를 분리합니다.
  - 쓰기 도구는 `app/ops/api/chat/agent/tools.py`의 `WRITE_TOOL_NAMES`에 등록하고, 서버 주입 인자(`user_id`/`idempotency_key`)가 필요하면 `adapt_mcp_tools()`에 래퍼를 추가합니다.

---

## 5. 코드 내부 일관성 규약

- **3계층 SRP & `core/` 슬라이스 비의존**
  - `router`(HTTP/DI/응답) → `service`(트랜잭션·도메인 규칙·Outbox) → `repository`(SQL/DB 전용) 순서를 엄격히 지킵니다.
  - `schemas.py`는 DB·웹 프레임워크를, `models.py`는 HTTP·Pydantic·`aio_pika`를 import하지 않습니다.
  - `core/{auth,dependencies,errors,metrics,outbox}.py`는 도메인 슬라이스와 `infra/`에 의존하지 않습니다(조립 루트 `core/runtime.py`와 `ops/api/core/errors.py`의 `ThreadLockUnavailableError`만 예외).
- **인자 & 트랜잭션 소유권**
  - 일반 CRUD 서비스는 `session: AsyncSession`(`OpsSessionDep`)을 받고 `service`가 `async with session.begin():`으로 원자 커밋합니다.
  - 외부 I/O 분리 서비스(`rag`, `chat`)와 워커(`outbox-relay`, `rag-worker`)는 `session_factory: async_sessionmaker[AsyncSession]`(내부 `repository.py`는 `session: AsyncSession`)으로 짧은 트랜잭션을 분리합니다.
  - `retrieval-service`는 `pool: AsyncConnectionPool[Any]`, `mcp-server`(SQLAlchemy Core)는 `engine: AsyncEngine`을 사용하며 **`repository.py`는 절대 `.begin()`/`commit()`을 호출하지 않습니다.**
- **예외 변환 & Fail-Closed**
  - CRUD/검색 `service.py`는 도메인 예외(`RepositoryNotFoundError`, `OptimisticLockConflictError`, `EvalSearchModeDisabledError` 등)를 발생시키고 `core/errors.py`에서 HTTP `{"code", "detail"}`로 변환합니다(`ApiError` 직접 raise는 `chat/service.py`·`guards.py`만 허용).
  - RAG 검색 장애 시 `RAG_SERVICE_UNAVAILABLE`로 Fail-Closed 처리해 `NO_RELEVANT_DOCUMENTS`와 절대 혼동하지 않습니다.
- **구조화 로깅 & 마스킹**
  - `app/`, `mcp_server/`, `migrations/`의 모든 `logger.*` 호출은 **lazy `%s` 포맷**(f-string 금지), **한국어 메시지 원칙**(기존 테스트 계약 문자열 제외), **`extra={"event": "<snake_case>"}` 필수**입니다.
  - 런타임/테스트에서 `print()`를 금지하며, 민감 키와 DSN 자격증명은 로깅 어댑터에서 자동 마스킹합니다.
- **Fail-Closed 설정 · 타입 · 복잡도**
  - 설정 클래스는 `BaseServiceSettings`를 상속하고 `app/shared/runtime/config.py`의 `PG_DSN_SCHEMES`, `require_positive_finite`, `require_non_negative_finite` 검증기를 재사용합니다.
  - LLM/ML/Webhook 재시도는 `0`회로 고정하며, 열거형은 `StrEnum`, 모든 비-`__init__.py` 파이썬 파일 상단에는 `from __future__ import annotations`를 선언합니다.
  - Ruff(`C901 <= 15`, 보안 규칙) 및 strict Mypy(`disallow_any_generics`, `warn_return_any` 등)를 통과해야 합니다.

---

## 6. 프론트엔드(`app/static/`) · 테스트(`tests/`) · PR 머지 게이트

- **프론트엔드(`app/static/`)**: 번들러 없는 ES Modules + 엄격 CSP를 사용합니다. `innerHTML`, `outerHTML`, `insertAdjacentHTML`, `document.write`, `eval(`, `new Function`, 인라인 `<script>`, `on*=` 핸들러는 **0건**이어야 하며(`tests/frontend/static_integrity.test.mjs` 자동 검증), `app/static/js/views/*` 간 직접 cross-import 대신 `main.js`가 콜백을 주입합니다.
- **테스트(`tests/`)**: `tests/conftest.py`는 서비스 격리 오염 방지를 위해 앱 모듈을 지연 import(lazy import)해야 합니다. 순수 유닛/SSE 파서·테스트 더블은 `tests/helpers.py`에, DB·라이브 통합 헬퍼는 `tests/integration/helpers.py`에 둡니다.
- **PR 머지 게이트**: 머지 전 아래 명령이 모두 종료 코드 `0`이어야 합니다.
  ```bash
  make lock-check && make check
  POSTGRES_HOST_PORT=5433 LITELLM_HOST_PORT=4001 make test-int
  ```

---

## 7. 공식 예외가 허용되는 유일한 근거 (3대 공식 예외)

임의(ad-hoc) 예외는 허용되지 않으며, 아래 **3가지 공식 아키텍처 예외**만 인정됩니다.

1. **`retrieval-service` `psycopg_pool` 예외**: `768m` RAM 상한 + PG 네이티브 3채널 RRF CTE / `hnsw.iterative_scan` / `pg_bigm` 실행을 위해 SQLAlchemy를 배제합니다.
2. **`api` LangGraph Checkpointer `psycopg_pool` 예외**: `AsyncPostgresSaver` SDK 생성자 계약(`autocommit=True`, `row_factory=dict_row`) 때문에 `psycopg_pool`을 직접 사용합니다.
3. **`mcp_server/` 독립 `.venv` & `core/{config,database,logging}.py` 자체 구현**: `app/shared/` 비의존 경계를 지키기 위해 자체 구현을 유지하며 `tests/unit/test_logging_and_metrics.py`로 로깅·마스킹 동등성을 검증합니다.

> 새로운 예외를 추가하려면 [`docs/architecture.md`](docs/architecture.md) 수준의 **ADR 근거**와 이를 CI에서 강제하는 **자동 격리/동등성 테스트**를 반드시 함께 제출해야 합니다.

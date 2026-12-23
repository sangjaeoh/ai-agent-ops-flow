# `AGENTS.md` — AI 코딩 에이전트 작업 규칙

> 본 문서의 모든 규칙은 정본 [`CONTRIBUTING.md`](CONTRIBUTING.md)에서 파생되며, 모순 시 `CONTRIBUTING.md` 및 [`docs/architecture.md`](docs/architecture.md)가 우선합니다.

## 1. 절대 무변경 경계 (Non-Negotiable Boundaries)
- **수정 절대 금지 파일**: `migrations/versions/0001_v4_0_baseline.py`, `.env`, `docs/` 전체 (`docs/architecture.md`, `docs/designs/*` 등).
- **동작 무변경 원칙**: 명시적 요청 없이 REST API 엔드포인트·응답, SSE 프레임·이벤트명, MCP 도구 스키마·기존 JSON 에러 키(`"message"`/`"detail"`/`"error"`), DB 스키마, Docker 진입점 동작을 변경하지 마십시오.
- **계약 보존 심볼**: `app/ops/api/core/dependencies.py`의 `OptionalOpsSessionFactoryDep` / `get_optional_ops_session_factory`는 문서 정합을 위해 삭제하지 마십시오.
- **대규모 이동·커밋 금지**: 임의의 대규모 디렉터리/파일 이동을 실행하지 마십시오(필요 시 별도 구조 개선 제안으로 보고). 사용자 요청 없이 `git commit`을 실행하지 마십시오.
- **0바이트 `__init__.py`**: `app/`, `mcp_server/`, `migrations/`, `scripts/` 내 모든 `__init__.py`는 반드시 **0바이트**를 유지하고, 구체 모듈 경로로 직접 import하십시오.

## 2. 5서비스 Import 격리 & 패키지 경계

| 서비스 / 패키지 | 허용 범위 | 절대 금지 Import |
| :--- | :--- | :--- |
| **`api`** (`app.ops.api`) | `app.ops.{api,common}`, `app.shared` | `kiwipiepy`, `aio_pika`, `alembic`, `pgvector`, `torch`, `onnxruntime`, `app.ops.worker`, `app.knowledge` |
| **`outbox-relay`** (`app.ops.worker`) | `app.ops.{worker,common}`, `app.shared`(비-HTTP) | `fastapi`, `httpx`, `langgraph`, `alembic`, `pgvector`, `kiwipiepy`, `app.ops.api`, `app.knowledge`, `app.shared.http` |
| **`retrieval-service`** (`app.knowledge.api`) | `app.knowledge.{api,common}`, `app.shared` | `sqlalchemy`, `alembic`, `langchain_core`, `langgraph`, `app.ops`, `app.knowledge.worker` |
| **`rag-worker`** (`app.knowledge.worker`) | `app.knowledge.{worker,common}`, `app.shared`(비-HTTP) | `fastapi`, `langgraph`, `langchain_core`, `alembic`, `torch`, `onnxruntime`, `app.ops`, `app.knowledge.api`, `app.shared.http` |
| **`mcp-server`** (`mcp_server`) | `mcp_server.*` (독립 `.venv`) | `app.shared`, `app.ops`, `app.knowledge`, `pgvector`, `langgraph`, `alembic` |

- **`app/shared/` 승격 기준**: 2개 이상 최상위/도메인 경계가 공용하고 프레임워크·프로세스 격리를 깨지 않는 경우만 배치합니다(역방향 `app.ops`/`app.knowledge`/`mcp_server` import 금지).
- **`app/<domain>/common/`**: 동일 도메인 `api`+`worker` 공용 모듈만 배치하며 `api`, `worker`, `fastapi`, `langgraph`, `aio_pika`(및 `knowledge/common`의 `sqlalchemy`) import를 금지합니다.
- **공식 예외 3종 외 임의 예외 금지**:
  1. `retrieval-service` `psycopg_pool` 예외 (`768m` RAM + PG 네이티브 RRF SQL)
  2. `api` LangGraph Checkpointer `psycopg_pool` 예외 (`AsyncPostgresSaver` SDK 계약)
  3. `mcp_server/` 독립 `.venv` 및 `core/{config,database,logging}.py` 자체 구현 (`tests/unit/test_logging_and_metrics.py` 패리티 검증)

## 3. 계층 SRP · 트랜잭션 · 예외 · 로깅 · 설정 불변식
- **3계층 SRP**: `router`(HTTP/DI) → `service`(트랜잭션·도메인 규칙·Outbox) → `repository`(SQL/DB) 순서를 지킵니다.
- **모듈 경계**: `schemas.py`는 DB·웹 프레임워크를, `models.py`는 HTTP·Pydantic·`aio_pika`를 import하지 않습니다.
- **`core/` 슬라이스 비의존**: `core/{auth,dependencies,errors,metrics,outbox}.py`는 도메인 슬라이스와 `infra/`를 import하지 않습니다(`core/runtime.py` 조립 루트와 `ops/api/core/errors.py`의 `ThreadLockUnavailableError`만 예외).
- **트랜잭션·인자 소유권**: CRUD는 `session: AsyncSession`, 외부 I/O 분리(`rag`, `chat`)·워커(`outbox-relay`, `rag-worker`)는 `session_factory`(리포지토리는 `session`), `retrieval-service`는 `pool: AsyncConnectionPool[Any]`, `mcp-server`는 `engine: AsyncEngine`을 받습니다. **`repository.py`에서 `.begin()`/`commit()` 호출은 절대 금지입니다.**
- **예외·Fail-Closed**: CRUD/검색 `service.py`는 도메인 예외를 발생시키고 `core/errors.py`에서 HTTP `{"code", "detail"}`로 매핑합니다(`ApiError` 직접 raise는 `chat/service.py`·`guards.py`만 허용). RAG 장애는 `RAG_SERVICE_UNAVAILABLE`로 Fail-Closed 처리하고 LLM/ML/Webhook 재시도는 `0`회를 유지합니다.
- **로깅 규약**: `app/`·`mcp_server/`·`migrations/`의 모든 `logger.*` 호출은 lazy `%s` 포맷(f-string 금지), 한국어 메시지 원칙(계약 문자열 제외), `extra={"event": "<snake_case>"}` 필수이며 런타임/테스트 내 `print()`는 금지합니다.
- **설정·타입·복잡도**: 비-`__init__.py` 파일 상단 `from __future__ import annotations` 필수, 열거형은 `StrEnum`, 설정은 `BaseServiceSettings` 상속 및 `app/shared/runtime/config.py` 공통 검증기 재사용, Ruff(`C901 <= 15`)·strict Mypy를 준수합니다.

## 4. 프론트엔드 · 테스트 · 새 슬라이스 규칙
- **프론트엔드(`app/static/`)**: 무번들러 ES Modules + 엄격 CSP. `innerHTML`/`outerHTML`/`insertAdjacentHTML`/`document.write`/`eval(`/new `Function`/인라인 스크립트·`on*=` 핸들러 0건 유지, `views/*` 간 cross-import 금지(`main.js` 콜백 연결).
- **테스트(`tests/`)**: `tests/conftest.py`는 앱 모듈을 지연 import해야 하며, 순수 유닛/더블은 `tests/helpers.py`, 통합 헬퍼는 `tests/integration/helpers.py`에 둡니다.
- **새 슬라이스 추가**:
  - `app/ops/api/<slice>/`: 0바이트 `__init__.py` + `OpsBase` 상속 + `migrations/env.py`·새 리비전 + `app/ops/api/main.py`·`test_import_isolation.py`(`EXPECTED_*`) 등록.
  - `app/knowledge/api/<slice>/`: `sqlalchemy`/`alembic` 금지 + `KnowledgePoolDep` + `statement_timeout` + `app/shared/contracts/` DTO + `require_internal_token` + `test_import_isolation.py`(`EXPECTED_*`) 등록.
  - `mcp_server/tools/`: `app.*` 금지 + `ops.v_*` VIEW·`migrations/runner.py`·`migrations/env.py` 3-way 동기화 + `rdb`/`external` 분리 + 쓰기 도구는 `WRITE_TOOL_NAMES`(서버 인자 주입 시 `adapt_mcp_tools()`) 등록.

## 5. 작업 완료 전 필수 검증 명령
변경 완료를 보고하기 전에 반드시 아래 명령을 실행해 종료 코드 `0`을 확인하십시오(런타임·DB·통합 경로 영향 시 통합 테스트 포함):
```bash
make lock-check && make check
POSTGRES_HOST_PORT=5433 LITELLM_HOST_PORT=4001 make test-int
```

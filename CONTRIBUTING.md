# 개발 가이드 (`CONTRIBUTING.md`)

새 기능을 추가하거나 기존 코드를 수정할 때 지키는 패키지 배치, 파일 구성, 계층 책임, 검증 기준을 정리한 문서입니다.
아키텍처 배경과 ADR 상세 근거는 [docs/architecture.md](docs/architecture.md)를 참고하세요.

---

## 1. 로컬 환경 준비와 PR 검증 게이트

이 저장소는 루트 앱(`.venv`)과 독립 MCP 서버(`mcp_server/.venv`) 2개의 가상환경을 사용합니다. Python 도구는 시스템 Python 대신 `uv run` 또는 `Makefile` 타깃으로 실행합니다.

```bash
cp .env.example .env
make setup             # 루트(.venv) + mcp_server(.venv) 동기화
make lock-check        # 양쪽 uv.lock 검증
make check             # ruff lint/format + mypy(루트 + mcp_server) + unit + frontend 테스트
POSTGRES_HOST_PORT=5433 LITELLM_HOST_PORT=4001 make test-int  # DB·통합 경로 변경 시 필수
```

PR 머지 전 위 검증 명령이 모두 종료 코드 `0`이어야 합니다.

---

## 2. 패키지 배치와 서비스 격리 원칙

### 최상위 디렉터리 역할

| 디렉터리 | 역할 | 경계 규칙 |
| :--- | :--- | :--- |
| `app/shared/` | 다중 도메인(`ops` + `knowledge`) 공용 계층 | 2개 이상 도메인이 공용하고 서비스 격리를 깨지 않는 코드만 배치. 도메인 패키지(`app.ops`, `app.knowledge`, `mcp_server`) 역방향 import 금지 |
| `app/<domain>/common/` | 동일 도메인 내 `api` + `worker` 공용 코드 | 설정, 공통 모델, 공용 클라이언트만 배치. `api`, `worker`, 웹·에이전트·브로커 프레임워크 import 금지 |
| `app/<domain>/api/` | HTTP API 서비스 진입점, 공통 커널, 기능 슬라이스 | `worker` import 금지 |
| `app/<domain>/worker/` | 비동기 백그라운드 워커 | `api`, `fastapi`, `app.shared.http` import 금지 |
| `app/static/` | 번들러 없는 ES Module 웹 콘솔 | 엄격 CSP 준수 |
| `mcp_server/` | 독립 빌드·독립 `.venv` MCP 도구 서버 | `app.*` import 금지 |
| `migrations/` | Alembic 스키마 마이그레이션 및 단일 부트스트랩(`runner.py`) | 초기 리비전(`0001_v0_1_0_initial.py`) 수정 금지, 변경 시 새 리비전 추가 |
| `scripts/` | 운영·시드·평가 CLI | 런타임 코드에서 import 금지(`print()` 허용) |
| `tests/` | `unit/`, `integration/`, `frontend/` | `tests/conftest.py`는 격리 오염 방지를 위해 앱 모듈을 지연 import |

### 5서비스 Import 격리 (`tests/unit/test_import_isolation.py` 자동 강제)

| 서비스 | 패키지 | 금지 Import |
| :--- | :--- | :--- |
| `api` | `app.ops.api` | `kiwipiepy`, `aio_pika`, `alembic`, `pgvector`, `torch`, `onnxruntime`, `app.ops.worker`, `app.knowledge` |
| `outbox-relay` | `app.ops.worker` | `fastapi`, `httpx`, `langgraph`, `alembic`, `pgvector`, `kiwipiepy`, `app.ops.api`, `app.knowledge`, `app.shared.http` |
| `retrieval-service` | `app.knowledge.api` | `sqlalchemy`, `alembic`, `langchain_core`, `langgraph`, `app.ops`, `app.knowledge.worker` |
| `rag-worker` | `app.knowledge.worker` | `fastapi`, `langgraph`, `langchain_core`, `alembic`, `torch`, `onnxruntime`, `app.ops`, `app.knowledge.api`, `app.shared.http` |
| `mcp-server` | `mcp_server` | `app.shared`, `app.ops`, `app.knowledge`, `pgvector`, `langgraph`, `alembic` |

### 0바이트 `__init__.py` 원칙

`app/`, `mcp_server/`, `migrations/`, `scripts/` 아래 모든 `__init__.py`는 반드시 **0바이트**를 유지합니다. 패키지 초기화 시 의도치 않은 모듈 로드를 막기 위해 배럴 re-export를 두지 않고 항상 구체 모듈 경로로 직접 import합니다.

---

## 3. 기능 슬라이스 파일 구성과 계층별 코드 책임

### HTTP API 서비스 (`app/<domain>/api/`)

공통 기반과 기능 슬라이스를 아래와 같이 나눕니다.

- `main.py` (필요 시 `server.py`): 앱 생성, 미들웨어·예외 핸들러·라우터 등록만 담당하는 Composition Root.
- `core/`: 앱 수명주기(`runtime.py`), DI(`dependencies.py`), 인증(`auth.py`), 전역 예외 매핑(`errors.py`), 지표·공통 유틸. 조립 루트(`core/runtime.py`)를 제외한 `core/` 모듈은 개별 기능 슬라이스나 `infra/`에 의존하지 않습니다.
- `infra/`: LLM, Redis, 외부 HTTP API, 관측 도구 등 외부 인프라 클라이언트 어댑터.
- `<slice>/`: 도메인 기능 단위 디렉터리. **슬라이스 간 직접 import는 금지**하며, 내부 파일은 아래 3계층 책임을 따릅니다.

| 파일명 | 들어가야 할 코드 | 금지 사항 |
| :--- | :--- | :--- |
| `router.py` | HTTP 경로 정의, 요청·응답 스키마 바인딩, FastAPI DI 연결, 서비스 호출 | 비즈니스 규칙, SQL/ORM 쿼리, 트랜잭션 제어(`begin`/`commit`) |
| `service.py` | 도메인 규칙, 트랜잭션 경계(`session.begin()`), Outbox 기록, 외부 I/O 조율, 도메인 예외 발생 | SQL 직접 작성, 웹 프레임워크 직접 의존(스트리밍 오케스트레이터 제외) |
| `repository.py` | DB 조회·저장 SQL/ORM 쿼리 전용 | `begin()`/`commit()`/`rollback()`, Outbox/이벤트 조립, HTTP·`schemas.py` import |
| `schemas.py` | Pydantic 입출력 DTO 및 필드 검증 | DB, ORM, 웹 프레임워크 import |
| `models.py` | ORM 테이블 정의 | HTTP, Pydantic, 브로커 라이브러리 import |

### 백그라운드 워커 (`app/<domain>/worker/`)

워커도 API와 같은 책임 분리를 따릅니다.
- `main.py`: 설정 로드, 로깅·시그널 처리, 리소스 기동·종료.
- `service.py`: 소비·폴링 루프, 백오프, 트랜잭션 경계, 비즈니스 흐름 조율.
- `repository.py`: DB 조회·갱신 쿼리 전용(트랜잭션 직접 시작/커밋 금지).

### MCP 도구 서버 (`mcp_server/`)

- `server.py`: 서버 진입점과 `/health`, `/ready` 시스템 라우트.
- `core/`: 독립 설정, DB 엔진, JSON 로거, 런타임, 읽기 전용 VIEW 메타데이터.
- `tools/`: 순수 비즈니스 로직과 FastMCP 도구 등록 어댑터를 분리합니다. DB 조회는 읽기 전용 `ops.v_*` VIEW만 허용하며, VIEW 추가 시 마이그레이션 권한(`migrations/runner.py`)과 Alembic 제외 목록(`migrations/env.py`)을 함께 맞춥니다.

---

## 4. 공통 코드 규칙

- **트랜잭션 소유권**: 일반 CRUD 서비스는 요청당 `AsyncSession`을 주입받아 `service.py`에서 `async with session.begin():`으로 커밋합니다. 외부 I/O를 분리해야 하는 서비스와 워커는 `session_factory`로 짧은 트랜잭션을 나눠 열고, `repository.py`에는 열린 `session`만 넘깁니다.
- **예외와 Fail-Closed**: 서비스는 도메인 예외를 발생시키고 `core/errors.py`에서 일괄 HTTP `{"code", "detail"}` 응답으로 변환합니다. 외부 검색·인프라 장애는 "결과 없음"과 섞지 않고 Fail-Closed 처리하며, LLM·ML·Webhook 자동 재시도는 0회를 유지합니다.
- **구조화 로깅**: `app/`, `mcp_server/`, `migrations/`의 모든 `logger.*` 호출은 lazy `%s` 포맷(f-string 금지), 한국어 메시지 원칙, `extra={"event": "<snake_case>"}`를 필수 포함합니다. 런타임과 테스트에서 `print()`는 금지합니다.
- **설정·타입·복잡도**: 설정 클래스는 공통 베이스(`BaseServiceSettings`)를 상속하고 공통 Fail-Closed 검증기를 재사용합니다. 열거형은 `StrEnum`, 모든 비-`__init__.py` 파일 상단에는 `from __future__ import annotations`를 선언하며 Ruff(`C901 <= 15`)와 strict Mypy를 통과해야 합니다.
- **프론트엔드(`app/static/`)**: `innerHTML`, `outerHTML`, `insertAdjacentHTML`, `document.write`, `eval(`, `new Function`, 인라인 `<script>`, `on*=` 핸들러를 금지합니다. 뷰(`js/views/*`)끼리 직접 import하지 않고 `main.js`에서 콜백으로 연결합니다.
- **테스트(`tests/`)**: 순수 유닛 헬퍼와 테스트 더블은 `tests/helpers.py`, DB·인프라 통합 헬퍼는 `tests/integration/helpers.py`에 둡니다. 새 슬라이스나 DB 테이블을 추가할 때는 `tests/unit/test_import_isolation.py`의 기대 목록도 함께 갱신합니다.

---

## 5. 아키텍처 공식 예외 (3종)

임의 예외는 허용하지 않으며, 아래 3가지 공식 예외만 인정합니다.

1. **`retrieval-service`의 `psycopg_pool` 직접 사용**: 768MiB 메모리 제한 안에서 PG 네이티브 3채널 RRF SQL을 실행하고 `sqlalchemy` 로드를 막기 위한 예외.
2. **`api` LangGraph Checkpointer의 `psycopg_pool` 직접 사용**: `AsyncPostgresSaver` SDK 생성자 계약(`autocommit=True`, `dict_row`)에 따른 예외.
3. **`mcp_server/` 독립 `.venv` 및 코어 자체 구현**: `app/shared/` 비의존 경계를 지키기 위한 예외(로깅·마스킹 동등성은 단위 테스트로 검증).

새로운 예외가 필요하면 [docs/architecture.md](docs/architecture.md)에 ADR 근거를 남기고, 이를 CI에서 강제하는 격리·동등성 테스트를 함께 추가해야 합니다.

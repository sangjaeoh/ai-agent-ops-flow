# 멀티모듈 모노레포 아키텍처 설계서 (`docs/monorepo-design.md`)

> **상태**: 구현 완료 (멀티모듈 모노레포 전환 반영)
> **적용 대상**: `ai-agent-ops-flow`
> **기준 문서**: [`docs/architecture.md`](architecture.md), [`docs/package-structure.md`](package-structure.md), [`AGENTS.md`](../AGENTS.md)
> **계약 불변 원칙**: 본 전환은 패키지·빌드·디렉터리 구조 개편이며, 외부 공개 계약(HTTP API, SSE, MCP 도구 스키마, PostgreSQL 스키마·3-Role 권한, 확정 마이그레이션 리비전 `0001_v0_1_0_initial.py` 내용)은 변경하지 않는다.

---

## 1. 배경 및 설계 목표

현행 저장소는 루트 단일 Python 프로젝트(`app/`, `migrations/`, `scripts/`, `tests/`)와 별도 최상위 폴더(`mcp_server/`, `web/`, `docker/`)가 공존하는 모듈러 모놀리스 구조다. 현재 구조에서도 AST 격리 테스트로 서비스 경계를 잘 방어하고 있으나, 다음 요구사항에 대응하기 위해 멀티모듈 모노레포로 구조를 고도화한다.

1. **도메인 응집도 강화**: `ops`와 `knowledge` 도메인의 API·워커·MCP·공용 모듈을 각 도메인 디렉터리 아래 완결적으로 배치한다.
2. **패키지·컨테이너 레벨의 물리적 의존성 격리**: `uv workspace`와 멀티타깃 Dockerfile을 도입해, `outbox-publisher`에 `fastapi`/`kiwipiepy`가 설치되지 않고 `db-migrations`에 웹·ML 패키지가 혼입되지 않도록 물리적으로 차단한다.
3. **수평 확장 슬롯 확보**: 향후 `frontend/admin`(어드민 콘솔) 및 `backend/knowledge/mcp`(지식 도메인 MCP 서버) 추가 시 기존 구조를 흔들지 않고 대칭적으로 확장할 수 있는 기반을 마련한다.
4. **과잉 설계(YAGNI) 배제**: 아직 존재하지 않는 `admin` 앱이나 두 번째 MCP 서버를 위한 빈 슬롯·선제 Node 워크스페이스는 만들지 않고, 실제 착수 시점에 점진 승격한다.
5. **기존 불변 경계 존중**: `0바이트 __init__.py`, `ops`/`knowledge` 2스키마·3-Role 격리, 확정 마이그레이션 리비전 무수정, `make lock-check && make check && make test-int` 검증 체계를 그대로 유지한다.

---

## 2. 최종 디렉터리 구조

```text
ai-agent-ops-flow/
├── pyproject.toml                         # Python uv workspace 루트 (명시적 members, dev/ml-prep 그룹, ruff/mypy/pytest)
├── uv.lock                                # Python 워크스페이스 단일 락파일 (mcp 제외)
├── docker-compose.yml                     # 전 서비스·인프라 실행 (서비스명 = 폴더명 통일)
├── Makefile                               # setup, lock-check, check, gen-openapi, test-int, up
├── .dockerignore                          # 루트 컨텍스트 Python 멀티타깃 빌드 최적화
├── .env.example
│
├── backend/                               # [백엔드 영역] 도메인별 응집 (단순 분류 폴더, 설정 파일 없음)
│   ├── shared/                            # 전 Python 워크스페이스 공용 커널
│   │   ├── pyproject.toml                 # name = "shared" (extras: [http], [broker], [pg-pool])
│   │   ├── src/shared/                    # contracts/, db/, http/, broker/, runtime/
│   │   └── tests/
│   │
│   ├── ops/                               # [Ops 도메인] Schema: ops, Role: ops_api_rw
│   │   ├── common/                        # ops 설정 · ORM (outbox.py / entities.py 분리)
│   │   │   ├── pyproject.toml             # name = "ops-common"
│   │   │   ├── src/ops_common/
│   │   │   └── tests/
│   │   ├── api/                           # Ops HTTP API + 5-Node LangGraph + /metrics
│   │   │   ├── pyproject.toml             # name = "ops-api"
│   │   │   ├── src/ops_api/               # main.py, core/, domain/, infra/, chat|directory|policies|posts|rag|system/
│   │   │   └── tests/
│   │   ├── outbox-publisher/              # Outbox 폴링 -> RabbitMQ 발행 워커 (웹·LLM·ML 배제)
│   │   │   ├── pyproject.toml             # name = "ops-outbox-publisher"
│   │   │   ├── src/ops_outbox_publisher/
│   │   │   └── tests/
│   │   └── mcp/                           # [독립 격리: workspace exclude] Ops MCP 서버 (Role: mcp_readonly, mcp 2.x)
│   │       ├── pyproject.toml             # name = "ops-mcp"
│   │       ├── uv.lock                    # 독립 락파일 (ops-api의 mcp 1.x와 메이저 충돌 격리)
│   │       ├── Dockerfile                 # 독립 컨텍스트 (./backend/ops/mcp)
│   │       ├── .dockerignore
│   │       ├── data/                      # kr_holidays_2025_2027.json
│   │       ├── src/ops_mcp/               # server.py, core/, tools/
│   │       └── tests/
│   │
│   └── knowledge/                         # [Knowledge 도메인] Schema: knowledge, Role: knowledge_rw
│       ├── common/                        # knowledge ORM(halfvec) · Kiwi 토크나이저 · LiteLLM ML 클라이언트
│       │   ├── pyproject.toml             # name = "knowledge-common"
│       │   ├── src/knowledge_common/
│       │   └── tests/
│       ├── api/                           # 2채널 하이브리드 RRF 검색 + Cross-Encoder 리랭킹 API
│       │   ├── pyproject.toml             # name = "knowledge-api"
│       │   ├── src/knowledge_api/         # main.py, core/, search/, sync/, system/
│       │   └── tests/
│       └── index-worker/                  # RabbitMQ 소비 -> 청킹·형태소·임베딩 색인 워커
│           ├── pyproject.toml             # name = "knowledge-index-worker"
│           ├── src/knowledge_index_worker/
│           └── tests/
│       # (향후 확장 시: backend/knowledge/mcp/ — ops/mcp와 동일 패턴으로 독립 uv.lock + Dockerfile 추가)
│
├── frontend/                              # [프론트엔드 영역]
│   └── web/                               # Next.js 16 Standalone 콘솔 + BFF (독립 컨텍스트 · 단일 앱 유지)
│       ├── package.json
│       ├── package-lock.json
│       ├── Dockerfile
│       ├── .dockerignore
│       ├── openapi.json                   # tools/export_openapi.py 산출물
│       ├── scripts/                       # check-api-types.mjs, check-lockfile.mjs
│       ├── src/
│       └── tests/                         # Vitest + standalone 보안/SSE 스모크
│   # (향후 admin 착수 시: frontend/admin/ 추가 + frontend/package.json Node 워크스페이스 & packages/{ui, api-client} 승격)
│
├── db/
│   └── migrations/                        # 1회성 스키마·LangGraph 체크포인터·3-Role GRANT 러너
│       ├── pyproject.toml                 # name = "db-migrations"
│       ├── alembic.ini                    # script_location = db_migrations:.
│       └── src/db_migrations/             # runner.py, env.py, script.py.mako, versions/0001_v0_1_0_initial.py
│
├── infra/
│   ├── docker/
│   │   └── python.Dockerfile              # 루트 컨텍스트 단일 멀티타깃 Dockerfile (워크스페이스 Python 5종 공용)
│   ├── postgres/                          # Dockerfile, postgresql.conf, 01-init-roles.sh
│   ├── rabbitmq/                          # rabbitmq.conf
│   └── litellm/                           # litellm_config.yaml
│
├── tools/                                 # 운영·시드·벤치마크·OpenAPI 추출·ONNX 준비 CLI (런타임 이미지 제외)
│   ├── _common.py
│   ├── export_openapi.py
│   ├── seed_data.py
│   ├── prepare_infinity_onnx.py
│   ├── eval_benchmark.py
│   └── eval/
│
├── data/                                  # seed/, eval_golden_set.json
├── tests/                                 # 크로스 도메인 통합 · AST/격리 검증 · OpenAPI 계약 · flows 동기화 테스트
│   ├── conftest.py
│   ├── unit/                              # 아키텍처 격리·일관성·계약 테스트 (전역 가드레일)
│   └── integration/                       # 실제 DB·Redis·RMQ·MCP E2E 통합 테스트
└── docs/                                  # architecture.md, flows.md, package-structure.md, monorepo-design.md 등
```

---

## 3. 패키지 의존성 그래프 및 네이밍 매핑

### 3.1 의존성 방향 (단방향 DAG)

```mermaid
flowchart TB
    subgraph Workspace["Python uv workspace (루트 uv.lock)"]
        SH["shared\n(contracts, runtime, db,\n[http], [broker], [pg-pool])"]

        OC["ops-common\n(config, models/outbox, models/entities)"]
        OA["ops-api\n(FastAPI, LangGraph, Redis, Langfuse)"]
        OP["ops-outbox-publisher\n(RabbitMQ Producer)"]

        KC["knowledge-common\n(ORM halfvec, Kiwi, ML Client)"]
        KA["knowledge-api\n(Hybrid RRF + Rerank)"]
        KW["knowledge-index-worker\n(RabbitMQ Consumer)"]

        DM["db-migrations\n(Alembic, LangGraph Setup, 3-Role GRANT)"]

        OC --> SH
        OA --> OC
        OA -->|"shared[http,pg-pool]"| SH
        OP -->|"ops_common.models.outbox"| OC
        OP -->|"shared[broker]"| SH

        KC --> SH
        KA --> KC
        KA -->|"shared[http]"| SH
        KW --> KC
        KW -->|"shared[broker]"| SH

        DM --> OC
        DM --> SH
    end

    subgraph Isolated["물리 격리 독립 빌드 (자체 lockfile & Dockerfile)"]
        OM["ops-mcp\n(FastMCP / mcp 2.x / ops.v_* VIEW 전용)"]
        FW["frontend/web\n(Next.js 16 Standalone / BFF)"]
    end

    FW -. "HTTP / SSE" .-> OA
    OA -. "Bearer HTTP" .-> KA
    OA -. "Bearer /mcp" .-> OM
```

- **도메인 간 0-의존**: `ops-*` 패키지와 `knowledge-*` 패키지는 어떤 방향으로도 상호 import할 수 없다.
- **마이그레이션 0-역의존**: `db-migrations`는 `ops-common` + `shared` + `alembic` + `langgraph-checkpoint-postgres`만 의존한다. `ops-api`(FastAPI·LangGraph 앱)와 `knowledge-common`(`kiwipiepy`)을 일체 의존하지 않는다.
- **MCP 완전 격리**: `ops-mcp`는 워크스페이스 패키지를 일체 참조하지 않으며 DB 접근도 `mcp_readonly` Role의 `ops.v_*` 읽기 전용 VIEW만 허용한다.

### 3.2 기존 경로 → 신규 경로 및 4종 네이밍 통일표

| 기존 경로 | 신규 폴더 경로 | `pyproject.toml` name | Python `import` 명 | `docker-compose.yml` 서비스명 | 빌드 방식 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `app/shared` | `backend/shared` | `shared` | `shared` | *(라이브러리)* | 워크스페이스 멤버 |
| `app/ops/common` (+ ORM 8종) | `backend/ops/common` | `ops-common` | `ops_common` | *(라이브러리)* | 워크스페이스 멤버 |
| `app/ops/api` | `backend/ops/api` | `ops-api` | `ops_api` | `ops-api` | `python.Dockerfile` (`target: ops-api`) |
| `app/ops/worker` | `backend/ops/outbox-publisher` | `ops-outbox-publisher` | `ops_outbox_publisher` | `outbox-publisher` | `python.Dockerfile` (`target: outbox-publisher`) |
| `mcp_server` | `backend/ops/mcp` | `ops-mcp` | `ops_mcp` | `ops-mcp` | 독립 `backend/ops/mcp/Dockerfile` |
| `app/knowledge/common` | `backend/knowledge/common` | `knowledge-common` | `knowledge_common` | *(라이브러리)* | 워크스페이스 멤버 |
| `app/knowledge/api` | `backend/knowledge/api` | `knowledge-api` | `knowledge_api` | `knowledge-api` | `python.Dockerfile` (`target: knowledge-api`) |
| `app/knowledge/worker` | `backend/knowledge/index-worker` | `knowledge-index-worker` | `knowledge_index_worker` | `index-worker` | `python.Dockerfile` (`target: index-worker`) |
| `migrations` + `alembic.ini` | `db/migrations` | `db-migrations` | `db_migrations` | `migration` | `python.Dockerfile` (`target: db-migrations`) |
| `web` | `frontend/web` | *(npm: `ai-agent-ops-flow-web`)* | *(TS)* | `web` | 독립 `frontend/web/Dockerfile` |
| `docker` | `infra` | — | — | *(인프라 설정)* | — |
| `scripts` | `tools` | — | — | *(운영 CLI)* | — |

> **내부 DNS 및 환경변수 정합 주의**: `docker-compose.yml` 서비스명을 `api → ops-api`, `retrieval-service → knowledge-api`, `mcp-server → ops-mcp`, `outbox-relay → outbox-publisher`, `rag-worker → index-worker`로 통일할 때 아래 기본 내부 URL과 로그 `service_name`을 동시에 갱신한다.
> - `frontend/web`: Compose `API_INTERNAL_URL` 기본값 `http://ops-api:8000` (코드 로컬 개발 폴백 `http://127.0.0.1:8000`)
> - `ops-api`: `RETRIEVAL_SERVICE_URL` 기본값 `http://knowledge-api:8002`, `MCP_SERVER_URL` 기본값 `http://ops-mcp:8001/mcp`
> - 각 서비스 `BaseServiceSettings.service_name`: `ops-api`, `outbox-publisher`, `knowledge-api`, `index-worker`, `ops-mcp`, `migration`

---

## 4. Python `uv workspace` 및 패키지 격리 설계

### 4.1 루트 `pyproject.toml` 규약

```toml
[tool.uv.workspace]
# 빈 확장 슬롯이나 비-패키지 디렉터리로 인한 uv lock 실패를 막기 위해 와일드카드 대신 명시 나열한다.
members = [
    "backend/shared",
    "backend/ops/common",
    "backend/ops/api",
    "backend/ops/outbox-publisher",
    "backend/knowledge/common",
    "backend/knowledge/api",
    "backend/knowledge/index-worker",
    "db/migrations",
]
exclude = ["backend/ops/mcp"]

[dependency-groups]
dev = [
    "mypy>=1.15,<2",
    "pytest>=8.3",
    "pytest-asyncio>=0.25",
    "ruff>=0.11",
]
ml-prep = [
    "optimum[onnxruntime]>=1.24",
    "onnx>=1.17",
    "huggingface-hub>=0.28",
    "transformers>=4.49",
    "torch>=2.0",
]

[[tool.uv.index]]
name = "pytorch-cpu"
url = "https://download.pytorch.org/whl/cpu"
explicit = true

[tool.uv.sources]
torch = [{ index = "pytorch-cpu", marker = "sys_platform == 'linux'" }]
shared = { workspace = true }
ops-common = { workspace = true }
knowledge-common = { workspace = true }

[tool.pytest.ini_options]
addopts = "--strict-markers --import-mode=importlib"
asyncio_mode = "auto"
asyncio_default_fixture_loop_scope = "function"
testpaths = [
    "backend/shared/tests",
    "backend/ops/common/tests",
    "backend/ops/api/tests",
    "backend/ops/outbox-publisher/tests",
    "backend/knowledge/common/tests",
    "backend/knowledge/api/tests",
    "backend/knowledge/index-worker/tests",
    "tests",
]
```

- **0바이트 `__init__.py` 호환**: 모든 멤버는 `[build-system]`(`uv_build` 또는 `hatchling`) + `src/<고유플랫명>/` 레이아웃을 사용한다. 상위 네임스페이스(`ops.*`)를 여러 패키지가 공유하지 않으므로 `site-packages` 덮어쓰기나 PEP 420 충돌 없이 0바이트 `__init__.py` 규칙을 100% 유지한다.
- **`ml-prep` 그룹 이관**: 루트가 순수 virtual workspace가 되므로 기존 `[project.optional-dependencies] ml-prep`을 `[dependency-groups] ml-prep`으로 옮긴다(`uv run --group ml-prep python tools/prepare_infinity_onnx.py`).

### 4.2 패키지별 의존성 매트릭스 (물리적 격리 기준)

| 패키지 | 허용 핵심 의존성 | 물리적으로 배제되는 의존성 |
| :--- | :--- | :--- |
| `shared` | `pydantic-settings`, `sqlalchemy[asyncio]`, `psycopg[binary]`, `structlog` + extras: `[http]`(`fastapi`, `uvicorn[standard]`), `[broker]`(`aio-pika`), `[pg-pool]`(`psycopg[pool]`) | `langgraph`, `kiwipiepy`, `pgvector`, `alembic`, `redis`, `langfuse` |
| `ops-common` | `shared` | `fastapi`, `aio-pika`, `langgraph`, `redis`, `kiwipiepy`, `pgvector`, `alembic` |
| `ops-api` | `shared[http,pg-pool]`, `ops-common`, `langgraph`, `langgraph-checkpoint-postgres`, `langchain-openai`, `langchain-mcp-adapters`, `langfuse`, `redis[hiredis]`, `prometheus-client`, `httpx` | `kiwipiepy`, `pgvector`, `aio-pika`, `alembic` |
| `ops-outbox-publisher` | `shared[broker]`, `ops-common` | `fastapi`, `uvicorn`, `langgraph`, `redis`, `kiwipiepy`, `pgvector`, `alembic` |
| `ops-mcp` *(독립 lock)* | `fastmcp`, `sqlalchemy[asyncio]`, `psycopg[binary]`, `httpx`, `pydantic-settings` | `shared` 포함 워크스페이스 패키지 전체, `fastapi`, `langgraph`, `kiwipiepy`, `aio-pika` |
| `knowledge-common` | `shared`, `pgvector`, `kiwipiepy`, `httpx` | `fastapi`, `aio-pika`, `langgraph`, `redis`, `alembic`, `ops-common` |
| `knowledge-api` | `shared[http]`, `knowledge-common` | `aio-pika`, `langgraph`, `redis`, `alembic`, `ops-common` |
| `knowledge-index-worker` | `shared[broker]`, `knowledge-common` | `fastapi`, `uvicorn`, `langgraph`, `redis`, `alembic`, `ops-common` |
| `db-migrations` | `shared`, `ops-common`, `alembic`, `langgraph-checkpoint-postgres`, `psycopg[binary]` | `fastapi`, `langgraph` 앱 코드, `kiwipiepy`, `knowledge-common`, `aio-pika`, `redis` |

### 4.3 `ops-common` 모델 분리 및 `db-migrations` 설계

- **ORM 모델 승격과 내부 모듈 분리**:
  - 기존 `app/ops/api/{domain,posts,policies,chat}/models.py`의 8개 테이블 ORM을 `backend/ops/common/src/ops_common/models/`로 이동하되, 파일을 **`outbox.py`(`OpsBase`, `DomainOutbox`)**와 **`entities.py`(나머지 8개 순수 SQLAlchemy ORM)**로 분리한다.
  - `db-migrations/src/db_migrations/env.py`는 `ops_common.models.outbox`와 `ops_common.models.entities`를 등록해 `OpsBase.metadata` 전체 9테이블을 추적한다. 이로써 `db-migrations → ops-api` 역의존이 완전히 제거된다.
  - `ops-outbox-publisher`는 AST 격리 테스트에서 `ops_common.models.entities` import를 금지해 기존 최소 접근 원칙을 유지한다.
- **`db/migrations` 자립 패키징**:
  - `alembic.ini`를 `db/migrations/alembic.ini`로 동거시키고 `script_location = db_migrations:.`로 설정해 로컬 editable 환경과 컨테이너 non-editable(`/app/alembic.ini`) 환경 모두에서 일관되게 동작하게 한다.
  - `versions/0001_v0_1_0_initial.py`는 내용 1바이트도 변경하지 않고 `git mv`만 수행한다.
  - `db_migrations/runner.py`의 `alembic` 지연 import 가드레일(테스트 `conftest` 오염 방지)은 그대로 유지한다.

---

## 5. Docker 빌드 및 오케스트레이션 설계

### 5.1 워크스페이스 5종 공용 멀티타깃 Dockerfile (`infra/docker/python.Dockerfile`)

워크스페이스 로컬 패키지(`shared`, `ops-common`, `knowledge-common`)를 참조하므로 **리포 루트(`.`)를 빌드 컨텍스트**로 사용한다. 레이어 캐시 무효화를 막기 위해 전 타깃에 **2단계 `uv sync` 패턴**을 고정한다.

```dockerfile
# syntax=docker/dockerfile:1.7

FROM python:3.12.10-slim-bookworm AS base
COPY --from=ghcr.io/astral-sh/uv:0.13 /uv /uvx /bin/
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    MALLOC_ARENA_MAX=2 \
    PATH="/app/.venv/bin:$PATH"
WORKDIR /app

# 1단계: 워크스페이스 메타데이터만 복사해 외부 의존성 레이어 캐싱
FROM base AS workspace-meta
COPY pyproject.toml uv.lock ./
COPY backend/shared/pyproject.toml ./backend/shared/
COPY backend/ops/common/pyproject.toml ./backend/ops/common/
COPY backend/ops/api/pyproject.toml ./backend/ops/api/
COPY backend/ops/outbox-publisher/pyproject.toml ./backend/ops/outbox-publisher/
COPY backend/knowledge/common/pyproject.toml ./backend/knowledge/common/
COPY backend/knowledge/api/pyproject.toml ./backend/knowledge/api/
COPY backend/knowledge/index-worker/pyproject.toml ./backend/knowledge/index-worker/
COPY db/migrations/pyproject.toml ./db/migrations/

# --- 예시 타깃 1: outbox-publisher (웹·LLM·ML 의존성 0건 초경량 이미지) ---
FROM workspace-meta AS build-outbox-publisher
RUN uv sync --frozen --package ops-outbox-publisher --no-install-workspace --no-dev
COPY backend/shared/src ./backend/shared/src
COPY backend/ops/common/src ./backend/ops/common/src
COPY backend/ops/outbox-publisher/src ./backend/ops/outbox-publisher/src
RUN uv sync --frozen --package ops-outbox-publisher --no-editable --no-dev

FROM python:3.12.10-slim-bookworm AS outbox-publisher
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 MALLOC_ARENA_MAX=2 PATH="/app/.venv/bin:$PATH"
WORKDIR /app
RUN groupadd --gid 10001 appuser && useradd --uid 10001 --gid 10001 --create-home --shell /usr/sbin/nologin appuser
COPY --from=build-outbox-publisher --chown=appuser:appuser /app/.venv /app/.venv
USER appuser
CMD ["python", "-m", "ops_outbox_publisher.main"]
```

- 동일 패턴으로 `ops-api`, `outbox-publisher`, `knowledge-api`, `index-worker`, `db-migrations` 5개 런타임 타깃을 제공한다.
- `db-migrations` 타깃만 예외적으로 `db/migrations/alembic.ini`와 `versions/`를 런타임 이미지에 포함하거나 패키지 데이터로 번들링한다.
- 루트 `.dockerignore`는 `frontend`, `backend/*/mcp`, `infra/postgres`, `infra/rabbitmq`, `infra/litellm`, `docs`, `data`, `tools`, `tests` 및 각 `**/tests`를 제외해 빌드 컨텍스트 전송량을 최소화한다.

### 5.2 완전 격리 서비스 2종 (독립 컨텍스트)

- **`backend/ops/mcp/Dockerfile`** (`context: ./backend/ops/mcp`, `mem_limit: 256m`): 자체 `pyproject.toml`, `uv.lock`, `data/`, `src/ops_mcp/`만 복사한다. 파일시스템 수준에서 타 백엔드 소스 접근이 불가능하다.
- **`frontend/web/Dockerfile`** (`context: ./frontend/web`, `mem_limit: 384m`): 기존 Next.js 16 standalone 멀티스테이지 빌드를 무변경 유지한다.

---

## 6. 프론트엔드 및 미래 수평 확장 전략

### 6.1 프론트엔드 2단계 전략 (`frontend/web` → `frontend/admin`)

- **현재 단계 (Phase 1 — 단일 앱 유지)**:
  - `web/`을 `frontend/web/`으로 이동하되 `package.json`, `package-lock.json`, `next.config.ts`, `Dockerfile`, `openapi.json` 구조를 그대로 유지한다.
  - `admin`이 없는 시점에 Node 워크스페이스를 선제 도입하지 않으므로 Next.js `standalone` 진입점 중첩, Tailwind v4 `@source` 누락, `check-lockfile.mjs` 파손 위험을 원천 회피한다.
- **확장 단계 (Phase 2 — `frontend/admin/` 실제 착수 시 체크리스트)**:
  1. `frontend/package.json`에 `"workspaces": ["apps/*", "packages/*"]`(또는 `["web", "admin", "packages/*"]`) 선언 및 루트 단일 `package-lock.json` 생성.
  2. 두 앱이 실제로 공유하는 프리미티브만 `frontend/packages/ui`, `frontend/packages/api-client`로 추출.
  3. 각 Next.js 앱의 `next.config.ts`에 `outputFileTracingRoot`와 `transpilePackages` 등록, CSS에 Tailwind v4 `@source` 선언 추가.
  4. `Dockerfile`과 `smoke-standalone.mjs`의 서버 진입점을 `.next/standalone/<app-path>/server.js`로 갱신하고, `check-lockfile.mjs`를 워크스페이스 구조에 맞게 수정.

### 6.2 백엔드 도메인 및 MCP 확장 절차

- **지식 도메인 MCP 추가 (`backend/knowledge/mcp/`)**:
  1. `backend/ops/mcp/` 구조를 복제해 `backend/knowledge/mcp/` 생성 (`pyproject.toml`, 독립 `uv.lock`, `Dockerfile`, `src/knowledge_mcp/`).
  2. 루트 `pyproject.toml`의 `exclude`에 `"backend/knowledge/mcp"` 추가.
  3. 전용 읽기 전용 DB Role/VIEW(또는 내부 `knowledge-api` 호출 토큰) 및 `docker-compose.yml`·`Makefile`(`setup-python`, `lock-check`, `typecheck`) 등록.
- **신규 백엔드 도메인 추가 (`backend/<domain>/`)**:
  - `common/`, `api/`, 필요 시 역할명 워커(`<role>-worker/` 또는 `<role>-publisher/`)를 생성하고 루트 `pyproject.toml`의 `members`와 `infra/docker/python.Dockerfile` 타깃, 아키텍처 격리 테스트 기대 목록을 동기화한다.

---

## 7. 테스트 · 도구 · CI/CD 운영 계약

### 7.1 테스트 2계층 배치 및 도구 실행

| 계층 | 위치 | 검증 범위 | 실행 방식 |
| :--- | :--- | :--- | :--- |
| **모듈 단위 테스트** | `backend/*/*/tests/` | 단일 패키지 내부 로직·스키마·헬퍼 | 루트 `uv run pytest` (`--import-mode=importlib`) |
| **MCP 독립 테스트** | `backend/ops/mcp/tests/` | MCP 도구·VIEW 메타데이터·독립 `.venv` 검증 | `uv run --directory backend/ops/mcp pytest` |
| **프론트엔드 테스트** | `frontend/web/tests/` | Vitest + Next.js standalone 보안/SSE 스모크 | `npm --prefix frontend/web run test` / `smoke` |
| **전역 가드레일·통합** | `tests/unit/`, `tests/integration/` | AST/의존성 격리, 0바이트 `__init__.py`, MCP VIEW↔GRANT, `flows.md` 동기화, OpenAPI 드리프트, 다중 서비스 E2E | `make test-unit`, `make test-int` |

- **`mypy` 중복 모듈 방지**: 각 워크스페이스 멤버가 `src/<pkg>/` 구조를 가지므로 `mypy` 타깃을 `backend/shared/src`, `backend/ops/*/src`, `backend/knowledge/*/src`, `db/migrations/src`, `tools`로 명시하고 `backend/ops/mcp`는 자체 `.venv`로 분리 검사한다.
- **단일 로컬 `.venv` 의존성 누수 보완**: 로컬 개발 시 `uv sync --all-packages`를 쓰면 전 워크스페이스 패키지가 한 `.venv`에 공존하므로, 미선언 패키지 import 누수를 잡기 위해 기존 AST 격리 테스트를 유지하고 CI에서 서비스별 `uv run --package <svc> --isolated` 또는 Docker 타깃 import 스모크를 병행한다.

### 7.2 `Makefile` 및 `.github/workflows/ci.yml` 주요 변경점

- `make setup-python`: `uv sync --frozen --all-packages` + `uv sync --directory backend/ops/mcp --frozen` *(독립 `ops-mcp` 단위 테스트용 dev 그룹 포함; 프로덕션 `backend/ops/mcp/Dockerfile`은 `--no-dev --no-editable` 사용)*
- `make setup-web`: `npm --prefix frontend/web ci`
- `make lock-check`: 루트 `uv lock --check` + `uv lock --directory backend/ops/mcp --check` + `node frontend/web/scripts/check-lockfile.mjs`
- `make gen-openapi`: `tools/export_openapi.py`가 `ops_api.main:create_app`을 로드해 `frontend/web/openapi.json`으로 출력 → `npm --prefix frontend/web run gen:api`
- `make prepare-onnx`: `uv run --group ml-prep python tools/prepare_infinity_onnx.py`
- `.github/workflows/ci.yml`: `cache-dependency-path`를 `frontend/web/package-lock.json`으로 갱신, `quality` 잡에 워크스페이스 패키지별 격리 확인 유지, `integration` 잡은 변경된 서비스 경로로 기존 테스트 통과 확인.

---

## 8. 주요 아키텍처 결정 기록 (ADR)

### ADR-M1: 도메인 중심 `backend/` + `frontend/` 최상위 대칭 채택
- **결정**: 플랫 `apps/` + `packages/` 대신 `backend/{shared, ops/*, knowledge/*}` + `frontend/web` + `db/migrations` 구조를 채택한다.
- **이유**: 이 프로젝트는 DB 스키마(`ops`, `knowledge`)와 권한 Role이 이미 도메인 단위로 강하게 분리돼 있다. 플랫 `apps/`는 한 도메인의 API·워커·MCP·공용 모듈을 3~4곳으로 흩어 응집도를 떨어뜨리지만, 도메인 중심 구조는 한 디렉터리에서 도메인 변경을 완결하면서도 `backend/`와 `frontend/`의 언어·빌드 경계를 깔끔히 나눈다.

### ADR-M2: `backend/ops/mcp` 워크스페이스 제외(독립 `uv.lock`·독립 `Dockerfile`)
- **결정**: `backend/ops/mcp/`는 도메인 응집을 위해 `backend/ops/` 아래에 두되, 루트 `uv workspace`에서 `exclude`하고 자체 `uv.lock`과 독립 컨텍스트 `Dockerfile`을 유지한다.
- **팩트 근거**: 현행 락파일 검증 결과 `ops-api`의 `langchain-mcp-adapters==0.3.2`는 `mcp<2.0.0,>=1.24.0`(고정 `1.30.0`)을 요구하는 반면, `ops-mcp`의 `fastmcp==4.2.10`은 `mcp<3.0.0,>=2.3.0`(고정 `2.3.0`)을 요구해 버전 교집합이 공집합이다. 아울러 `ops-mcp`는 `mem_limit: 256m`과 최소 공격 표면(ADR-3)을 유지해야 한다.
- **재평가 조건**: `langchain-mcp-adapters`가 `mcp>=2.3`을 공식 지원하고 `backend/shared`의 무의존 로깅 코어 분리가 유리해질 때 통합을 재검토한다.

### ADR-M3: `frontend/` Node 워크스페이스 지연 도입 (YAGNI)
- **결정**: `frontend/web/` 자리만 먼저 확보하고, Node 워크스페이스(`packages/ui`, `packages/api-client`)는 `frontend/admin/` 실제 착수 시점에 도입한다.
- **이유**: 소비자가 1개뿐일 때 미리 추출하면 Next.js 16 `standalone` 경로 중첩·Tailwind v4 `@source`·락파일 검증 스크립트 유지 비용만 선지불하게 된다.

### ADR-M4: 워커 역할 명시 네이밍 (`outbox-publisher`, `index-worker`) 및 `knowledge/api` 통일
- **결정**: HTTP 진입점은 양 도메인 모두 `api/`로 통일하고, 비동기 워커는 `worker/` 대신 역할이 드러나는 `outbox-publisher/`(Producer)와 `index-worker/`(Consumer)로 명명하며 `docker-compose.yml` 서비스명과 일치시킨다.
- **이유**: 두 워커는 I/O 방향·메모리 상한(`256m` vs `768m`)·장애 모드가 완전히 다르며, 향후 도메인 내 두 번째 워커 추가 시 `worker/` 단일 폴더는 확장이 막힌다.

---

## 9. 단계별 마이그레이션 실행 로드맵 및 검증 게이트

> 착수 전 [`AGENTS.md`](../AGENTS.md) §1 불변 경계(대규모 디렉터리 이동, 진입점 변경, `docs/architecture.md`·`docs/package-structure.md` 개정)에 대한 명시적 변경 브리프 합의를 전제로 한다.

1. **1단계 — 비-Python 경계 우선 이동**
   - `docker/` → `infra/`, `web/` → `frontend/web/` 이동 (`git mv`).
   - `docker-compose.yml`, `Makefile`, `.github/workflows/ci.yml`, `scripts/export_openapi.py`, `.dockerignore` 경로 동기화.
   - 중간 게이트: `make lock-check && make check && make build-frontend && make smoke-frontend` 통과.
2. **2단계 — Python `uv workspace` 골격 및 공용/모델 계층 전환**
   - 루트 `pyproject.toml`을 workspace 루트로 개편하고 `backend/shared`, `backend/ops/common`, `backend/knowledge/common` 패키지(`src/` + 0바이트 `__init__.py`) 생성.
   - `ops` ORM 8종을 `backend/ops/common/src/ops_common/models/entities.py`로 승격하고 `outbox.py`와 분리.
3. **3단계 — 실행 서비스 · MCP · 마이그레이션 · 도구 이동 및 멀티타깃 Dockerfile 적용**
   - `ops/api`, `ops/outbox-publisher`, `ops/mcp`(독립 `uv.lock`), `knowledge/api`, `knowledge/index-worker`, `db/migrations`(`alembic.ini` 동거, `0001_v0_1_0_initial.py` 무수정 `git mv`), `tools/` 이동 및 import 일괄 치환.
   - `infra/docker/python.Dockerfile` 멀티타깃 도입 및 `docker-compose.yml` 서비스명·내부 URL·진입점 동기화.
4. **4단계 — 테스트 · 가드레일 · 정본 문서 동기화 및 최종 게이트**
   - 단위 테스트 모듈별 재배치, `tests/unit/test_import_isolation.py` 및 `tests/unit/test_code_consistency.py` 경로·기대 목록 동기화.
   - [`docs/architecture.md`](architecture.md), [`docs/package-structure.md`](package-structure.md), [`docs/flows.md`](flows.md) 동기화.
   - 최종 필수 게이트:
     ```bash
     make lock-check && make check && make build-frontend && make smoke-frontend
     make test-int
     docker compose up -d --build && make seed
     ```
   - 고위험 영역(마이그레이션·격리 테스트·CI·Docker 빌드) 변경에 대한 독립 서브에이전트 적대적 리뷰(`CRITICAL`/`HIGH` 0건) 후 마감.

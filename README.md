# ai-agent-ops-flow

[![CI](https://github.com/sangjaeoh/ai-agent-ops-flow/actions/workflows/ci.yml/badge.svg)](https://github.com/sangjaeoh/ai-agent-ops-flow/actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/Python-3.12--3.13-18181b?style=flat-square)
![Next.js](https://img.shields.io/badge/Next.js-16-18181b?style=flat-square)
![Docker Compose](https://img.shields.io/badge/Docker%20Compose-12%20Containers-52525b?style=flat-square)

사내 게시판·규정 관리와 LangGraph 기반 AI 에이전트 채팅을 함께 제공하는 웹 콘솔입니다. RAG 문서 검색과 MCP 도구를 연동해 사내 규정 안내, 직원 정보 조회, 승인 기반 알림 발송을 처리합니다.

<p align="center">
  <img src="./assets/readme/console-chat-rag.png" width="100%" alt="Ops Flow 웹 콘솔 채팅 화면: POL-EXPENSE 규정과 12월 연말 팀 회식비 한시 상향 공지 RAG 근거 답변">
</p>

<details>
<summary>사람 승인 화면 보기</summary>
<br>
<p>직원 DB에서 잔여 연차를 조회한 뒤 외부 알림 같은 쓰기 도구를 부르면 실행을 멈추고 승인 카드를 띄웁니다. 승인 버튼을 눌러야 중복 방지 키를 붙여 한 번만 보냅니다.</p>
<p align="center">
  <img src="./assets/readme/console-chat-hitl.png" width="100%" alt="Ops Flow 웹 콘솔 사람 승인 카드: 잔여 연차 조회 후 총무팀 알림 채널 웹훅 발송 승인 대기 화면">
</p>
</details>

<details>
<summary>문서 동기화 대시보드 보기</summary>
<br>
<p>게시글과 규정이 비동기 파이프라인을 거쳐 검색 색인에 반영되는 현황을 5초마다 새로 불러옵니다. 최근 목록에서 원문을 바로 열 수 있습니다.</p>
<p align="center">
  <img src="./assets/readme/console-sync.png" width="100%" alt="Ops Flow 웹 콘솔 동기화 상태 대시보드: 검색 반영 완료 25건과 최근 문서 반영 내역">
</p>
</details>

## 빠른 실행

### 사전 요구사항

- **Docker, Docker Compose**: 컨테이너 12개를 띄웁니다. 메모리 8 GiB 이상과 ONNX 캐시용 디스크 몇 GB를 권장합니다.
- **Python 3.12~3.13, `uv`**: 워크스페이스와 독립 `backend/ops/mcp` 가상 환경을 맞춥니다.
- **Node.js 22 이상**: `frontend/web/` Next.js 16 콘솔을 빌드하고 테스트할 때 필요합니다.
- **Google Gemini API 키**: [infra/litellm/litellm_config.yaml](infra/litellm/litellm_config.yaml)의 채팅 모델을 호출할 때 씁니다.

### 실행과 종료

```bash
# 1. 환경 변수 템플릿 복사 후 .env에 GEMINI_API_KEY 입력
cp .env.example .env

# 2. 의존성 동기화와 오프라인 ONNX INT8 모델 캐시 생성, 최초 1회는 몇 분 소요
make setup
make prepare-onnx

# 3. 스택 기동, 준비 확인, 초기 데이터 25건 적재와 색인 대기
make up
curl -s http://127.0.0.1:8000/ready   # 200 확인 후 다음 단계 실행
make seed
```

```bash
make down                 # 컨테이너 중지, PostgreSQL 볼륨 유지
docker compose down -v    # 컨테이너와 PostgreSQL 볼륨 초기화
```

> [!NOTE]
> - 적재가 끝나면 `http://127.0.0.1:3000`에서 `/chat`, `/posts`, `/policies`, `/sync` 화면을 열 수 있습니다. OpenAPI 문서는 `http://127.0.0.1:8000/docs`에 있습니다.
> - `make prepare-onnx`는 `BAAI/bge-m3`와 `BAAI/bge-reranker-v2-m3`를 로컬 CPU에 맞게 양자화해 `.cache/infinity_onnx/`에 캐싱합니다.
> - `GEMINI_API_KEY`가 비어 있어도 `make up`과 `make seed`는 통과하고, 첫 채팅 요청에서 실패합니다. 전체 환경 변수와 기본값은 [.env.example](.env.example)에 정리되어 있습니다.

<details>
<summary>동작 확인 시나리오</summary>
<br>

1. **하이브리드 RAG 질의**: 채팅창에 `"이번 달 팀 회식비 한도가 얼마인가요?"`를 입력하면 `POL-EXPENSE` 기본 규정과 12월 한시 상향 공지를 근거로 답합니다.
2. **MCP 조회와 사람 승인**: `"내 남은 연차 확인하고 총무팀에 휴가 알림 보내주세요"`를 입력하면 잔여 연차를 조회한 뒤 총무팀 알림 승인 카드를 띄웁니다.
3. **문서 저장과 비동기 색인**: 운영자 계정으로 게시글이나 규정을 저장한 뒤 `/sync` 화면에서 색인이 끝나는지 확인합니다.

</details>

<details>
<summary>자주 겪는 문제 해결</summary>
<br>

- **로컬 포트 충돌**: 호스트에서 `5432`, `6379`, `5672`, `8000` 포트를 이미 쓰고 있다면 `.env`의 `*_HOST_PORT`를 바꾼 뒤 `make up`을 다시 실행하세요.
- **ONNX 캐시 없음 오류**: `.cache/infinity_onnx/`가 없으면 기동이 막힙니다. `make prepare-onnx`를 먼저 실행하세요.
- **`make seed` 60초 타임아웃**: 첫 워밍업 중 CPU 부하로 초과할 수 있습니다. 시드는 중복을 건너뛰므로 다시 실행하거나 `uv run --frozen --all-packages python tools/seed_data.py --wait --timeout 180`을 쓰세요.
- **상태와 로그 확인**: `docker compose ps`와 `docker compose logs -f ops-api index-worker knowledge-api`로 확인합니다.

</details>

## 아키텍처와 주요 설계

코드는 업무 영역 `ops`, 검색·색인 영역 `knowledge`, 독립 도구 서버 `ops-mcp` 세 영역으로 나누고, 일회성 `migration` 러너와 Next.js `web`까지 총 12개 컨테이너로 묶었습니다.

<p align="center">
  <img src="./assets/readme/architecture.svg" width="100%" alt="ai-agent-ops-flow 시스템 아키텍처: Web, MCP, Ops, Knowledge 도메인 서비스와 Core Infrastructure, AI Gateway와 외부 연동 구조">
</p>

### 문제별 설계 선택

| 다루는 문제 | 적용한 방식 |
| :--- | :--- |
| **쓰기·색인 정합성** | • Transactional Outbox와 RabbitMQ 비동기 색인<br />• 행 락 직렬화로 수정·삭제 순서 보장 |
| **한국어 검색 품질** | • `BAAI/bge-m3`·Kiwi 기반 RRF 하이브리드 RAG 검색<br />• `BAAI/bge-reranker-v2-m3` 로컬 리랭킹 |
| **쓰기 도구 안전성** | • LangGraph 중단·재개 기반 사람 승인<br />• 허용 채널 검증과 멱등키 무재시도 1회 발송 |
| **권한·프롬프트 격리** | • PostgreSQL 스키마·Role 분리와 MCP 읽기 뷰<br />• 서버 사번 직접 주입과 검색 문서 격리 |
| **장애 격리·관측성** | • 검색·ML 장애 시 추측 없는 Fail-Closed<br />• `X-Trace-Id` JSON 로그 · Prometheus · Langfuse |

### 서비스와 코드 경로

| 서비스 | 포트 | 소스 경로 | 역할 | DB 권한 |
| :--- | :--- | :--- | :--- | :--- |
| **`web`** | `3000` | [`frontend/web/`](frontend/web/) | • Next.js 웹 콘솔 UI<br />• 백엔드 API·SSE 중계 | — |
| **`ops-api`** | `8000` | [`backend/ops/api/`](backend/ops/api/) | • 게시판·사내 규정 CRUD<br />• LangGraph AI 에이전트 채팅 | `ops_api_rw` |
| **`outbox-publisher`** | — | [`backend/ops/outbox-publisher/`](backend/ops/outbox-publisher/) | • Outbox 변경 이벤트 조회<br />• RabbitMQ 비동기 발행 | `ops_api_rw` |
| **`index-worker`** | — | [`backend/knowledge/index-worker/`](backend/knowledge/index-worker/) | • 문서 동기화 큐 소비<br />• 청킹·형태소 분석·임베딩 색인 | `knowledge_rw` |
| **`knowledge-api`** | `8002` | [`backend/knowledge/api/`](backend/knowledge/api/) | • 하이브리드 RAG 검색<br />• 로컬 리랭킹과 동기화 상태 제공 | `knowledge_rw` |
| **`ops-mcp`** | `8001` | [`backend/ops/mcp/`](backend/ops/mcp/) | • 사내 DB 조회 도구 제공<br />• 외부 웹훅 알림 발송 | `mcp_readonly` |
| **`migration`** | — | [`db/migrations/`](db/migrations/) | • DB 스키마 마이그레이션<br />• 초기 권한·체크포인터 구성 | 슈퍼유저 |

- **공용 커널**: [`backend/shared/`](backend/shared/)에 두며 도메인 간 직접 import를 막습니다.
- **인프라·데이터·도구**: 컨테이너·DB·게이트웨이 설정은 [`infra/`](infra/), 평가 데이터는 [`data/`](data/), 운영 스크립트는 [`tools/`](tools/)에 있습니다.
- **상세 흐름**: 전체 HTTP 라우트와 에이전트·MCP 도구 6종 명세는 [docs/flows.md](docs/flows.md)에 정리되어 있습니다.

## 테스트와 RAG 품질 평가

```bash
# Python·웹 락 파일, 린트, 포맷, strict Mypy, 단위·패키지 격리·OpenAPI 정합·ESLint·Vitest
make lock-check && make check

# Next.js standalone 빌드와 보안 헤더, Nonce CSP, SSE 스모크 검증
make build-frontend && make smoke-frontend

# 인프라 3종 기동 후 ops_flow_test DB로 통합 테스트 실행, GEMINI_API_KEY 불필요
docker compose up -d --wait postgres redis rabbitmq
make test-int
```

### RAG 품질 평가

```bash
uv run --frozen --all-packages python tools/eval_benchmark.py
```

- **실행 전제**: 스택 기동과 `make seed` 완료, `.env`에 `ALLOW_EVAL_SEARCH_MODE=true` 설정
- **평가 방식**: 외부 LLM 없이 [data/eval_golden_set.json](data/eval_golden_set.json) 5개 유형 20문항으로 `vector`, `lexical`, `hybrid_rerank` 비교
- **통과 기준**: `hybrid_rerank >= vector`, `Hit@5 >= 0.80`, `MRR >= 0.70`, 답변 불가 질의 거절률 `>= 80%`

## 정본 문서 안내

| 문서 | 다루는 내용 |
| :--- | :--- |
| [docs/architecture.md](docs/architecture.md) | 서비스 구성, 데이터 경계, 주요 설계 결정 |
| [docs/flows.md](docs/flows.md) | 전체 API 라우트, 워커, MCP 도구 실행 흐름 |
| [docs/api-contract.md](docs/api-contract.md) | HTTP 요청·응답 형식과 오류 규격 |
| [docs/package-structure.md](docs/package-structure.md) | 패키지 구조, 모듈 경계, 기능 확장 방법 |
| [docs/coding-conventions.md](docs/coding-conventions.md) | 백엔드·프론트엔드 구현과 운영 규칙 |
| [docs/comment-conventions.md](docs/comment-conventions.md) | 주석 작성 기준과 코드·문서 동기화 원칙 |
| [docs/verification-and-review.md](docs/verification-and-review.md) | 테스트 계층, 완료 검증 게이트, 리뷰 절차 |
| [docs/adversarial-review.md](docs/adversarial-review.md) | 코드 리뷰 점검 기준과 출력 형식 |
| [AGENTS.md](AGENTS.md) | AI 코딩 에이전트 작업 규칙과 문서 안내 |

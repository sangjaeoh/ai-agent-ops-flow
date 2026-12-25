# 코드 및 런타임 불변식 (`docs/coding-conventions.md`)

> 계층별 코드 작성 기준과 런타임 불변식입니다.

---

## 1. 트랜잭션과 DB 리소스 소유권
- 트랜잭션은 `service.py`가 소유합니다. `repository.py`는 열린 세션만 받아 쿼리를 실행하고 `begin`/`commit`/`rollback`을 호출하지 않습니다.
- 작업 성격에 따라 리소스 주입 방식을 통일합니다.
  - **`ops` API 전 라우터·서비스 및 인증 가드**: 요청 수명 `yield` 세션(`OpsSessionDep`)을 두지 않고 `OpsSessionFactoryDep`(`async_sessionmaker[AsyncSession]`) 단일 패턴으로 단명 세션을 열고 닫아 2-커넥션 자가 데드락을 원천 차단하고, 외부 I/O 구간에는 DB 커넥션을 점유하지 않습니다.
  - **백그라운드 워커**: 세션 팩토리로 트랜잭션을 브로커·임베딩 I/O와 분리해 짧게 유지합니다.
  - **검색 서비스 (`knowledge-api`)**: 세션 팩토리로 단명 `REPEATABLE READ READ ONLY` 트랜잭션을 열어 모든 쿼리에 타임아웃을 걸고, 임베딩·리랭킹 외부 I/O 구간에는 DB 커넥션을 점유하지 않습니다.
  - **독립 MCP 서버**: 읽기 전용 엔진만 주입받습니다.
- **대용량 원문 보호 (`SELECT *` 금지)**: `knowledge.source_documents`는 `raw_body` TOAST 컬럼을 포함하므로 상태 조회·락 조회·검색 JOIN 전 경로에서 `SELECT *`를 금지하고 필요한 컬럼만 명시 조회합니다.
- **2-계층 무결성 경계 (DB `CHECK` vs 앱 검증)**: 보안·프로토콜·워터마크·자연키·수치 경계처럼 닫힌 불변식은 DB `CHECK`와 명시적 제약 이름으로 강제하고, 개방형 도메인 어휘(`source_type`, `category`, `last_error_code`)와 다중 컬럼 상태 전이는 앱 계층(Pydantic·서비스)이 책임집니다.

---

## 2. 예외 처리 · Fail-Closed · 무재시도
- 서비스는 도메인 예외만 던지고, 전역 핸들러가 RFC 9457 `application/problem+json` (`{"type", "title", "status", "code", "detail", "instance", "trace_id"}` + 422 `errors[]`)으로 바꿉니다. *(인증 가드와 스트리밍 진입 계층만 예외)*
- Fail-Closed 원칙:
  - 검색·ML·인프라 장애를 빈 결과로 숨기지 않고 장애 시그널이나 5xx로 돌려줍니다.
  - 잘못된 입력을 기본값으로 치환하지 않고 4xx로 거부합니다.
  - 운영 환경(`production`)에서 기본 시크릿·필수 토큰이 빠지거나 `DEFAULT_USER_ID` 폴백이 남아 있으면 기동 단계에서 바로 실패합니다.
- 앱 계층의 LLM·ML·웹훅 호출과 LiteLLM의 ML(`ops-embed`/`ops-rerank`)·타임아웃 경로는 자동 재시도 없이(`0`회) 실패시키고(`ops-chat` 비-타임아웃 429/5xx만 LiteLLM 게이트웨이에서 1회 재시도 후 폴백), 외부 HTTP 요청은 리다이렉트를 막아 SSRF를 방어합니다.

---

## 3. 구조화 로깅
- 런타임(`backend/*/src`, `backend/*/*/src`)과 `db/migrations/src/`의 모든 `logger.*` 호출은 lazy `%s` 포맷(사전 문자열 포맷 금지), 한국어 메시지, `extra={"event": "<snake_case>"}`를 지킵니다.
- 런타임과 테스트 코드에서는 `print()`를 금지합니다(`tools/` 운영 CLI만 예외).

---

## 4. 타입 · 설정 · 코드 복잡도
- 0바이트 `__init__.py`를 제외한 모든 Python 모듈 최상단에 `from __future__ import annotations`를 선언합니다.
- 도메인 열거형은 `StrEnum`, 서비스 설정은 공통 설정 베이스 클래스와 공통 Fail-Closed 검증기를 재사용합니다.
- 모든 Python 코드는 strict Mypy와 Ruff(보안 룰, 순환 복잡도 `C901 <= 15`)를 통과해야 합니다.

---

## 5. 프론트엔드 (Next.js 16) · 엄격 Nonce CSP · BFF 경계
- `frontend/web/`은 TypeScript strict, FastAPI OpenAPI 기반 자동 타입 생성(`frontend/web/openapi.json` → `frontend/web/src/lib/api/schema.d.ts`), TanStack Query v5, Zod v4, Tailwind CSS v4 + shadcn/ui 합성 패턴을 유지합니다.
- 위험한 HTML 삽입(`dangerouslySetInnerHTML`, `innerHTML`, `outerHTML`, `insertAdjacentHTML`, `document.write`)·동적 코드 실행(`eval`, `new Function`)·JSX 인라인 `style=` 속성을 금지하고, `src/proxy.ts`의 요청별 Nonce CSP와 `next.config.ts` 전역 보안 헤더를 유지합니다.
- BFF 프록시(`frontend/web/src/lib/bff-proxy.ts`)는 15 REST + 2 SSE 화이트리스트, 경로 순회 차단, 1 MiB 요청 상한, `redirect: "manual"`, 무버퍼 SSE(`compress: false`) 및 클라이언트 중단 시 업스트림 즉시 취소 전파를 강제합니다.
- 단방향 계층 의존성과 `features/*` 간 교차 import 금지를 `frontend/web/tests/static-integrity.test.ts`로 자동 검증합니다.

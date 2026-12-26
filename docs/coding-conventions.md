# 코드 및 런타임 불변식

---

## 1. 트랜잭션과 DB 리소스 소유권

트랜잭션은 `service.py`가 소유합니다. `repository.py`는 열린 세션만 받아 쿼리를 실행하며 `begin`, `commit`, `rollback`을 호출하지 않습니다.

- **`ops` API 라우터·서비스·인증 가드**: 요청 수명 `yield` 세션 대신 `async_sessionmaker[AsyncSession]` 기반 `OpsSessionFactoryDep`로 짧은 세션을 열고 닫습니다. 2-커넥션 자가 데드락을 막고, 외부 I/O 동안 DB 커넥션을 점유하지 않습니다.
- **백그라운드 워커**: 세션 팩토리로 트랜잭션을 브로커·임베딩 I/O와 분리해 짧게 유지합니다.
- **검색 서비스 `knowledge-api`**: 세션 팩토리로 `REPEATABLE READ READ ONLY` 트랜잭션을 열어 모든 쿼리에 타임아웃을 겁니다. 임베딩과 리랭킹 I/O 구간에는 DB 커넥션을 잡지 않습니다.
- **독립 MCP 서버**: 읽기 전용 엔진만 주입받습니다.
- **대용량 원문 보호**: `knowledge.source_documents`에는 `raw_body` TOAST 컬럼이 들어 있습니다. 상태 조회, 락 조회, 검색 JOIN 전 경로에서 `SELECT *`를 금지하고 필요한 컬럼만 명시해 조회합니다.
- **DB 제약과 앱 검증 분담**: 보안, 프로토콜, 워터마크, 자연키, 수치 경계처럼 닫힌 불변식은 명시적 이름의 DB `CHECK` 제약으로 강제합니다. `source_type`, `category`, `last_error_code` 같은 개방형 어휘와 다중 컬럼 상태 전이는 Pydantic과 서비스 계층이 책임집니다.

---

## 2. 예외 처리, Fail-Closed, 무재시도

- 서비스는 도메인 예외만 던지며 FastAPI `HTTPException`은 직접 쓰지 않습니다. 전역 핸들러가 이를 RFC 9457 `application/problem+json` 형식으로 바꾸며, `type`, `title`, `status`, `code`, `detail`, `instance`, `trace_id` 필드와 422 전용 `errors[]`를 채웁니다. `core/`와 채팅 스트리밍 진입 계층만 `ApiError`를 예외로 씁니다.
- **Fail-Closed 원칙**:
  - 검색, ML, 인프라 장애를 빈 결과로 숨기지 않고 장애 시그널이나 5xx로 응답합니다.
  - 잘못된 입력을 기본값으로 치환하지 않고 4xx로 거부합니다.
  - 환경과 무관하게 빈 필수 토큰(`INTERNAL_API_TOKEN`, 활성 시 `MCP_API_TOKEN`), 잘못된 URL/스킴, 수치 경계, 종료 예산 초과가 있으면 기동 단계에서 바로 실패합니다.
- **무재시도와 SSRF 차단**: 앱 계층의 LLM·ML·웹훅 호출과 LiteLLM의 `ops-embed`·`ops-rerank`·타임아웃 경로는 자동 재시도 없이 0회로 실패시킵니다. `ops-chat`의 비-타임아웃 429/5xx만 LiteLLM 게이트웨이에서 1회 재시도한 뒤 폴백으로 넘기며, 외부 HTTP 요청은 리다이렉트를 막아 SSRF를 방어합니다.

---

## 3. 구조화 로깅

- `backend/*/src`, `backend/*/*/src`, `db/migrations/src/`의 모든 `logger.*` 호출은 lazy `%s` 포맷, 한국어 메시지, `extra={"event": "<snake_case>"}`를 지켜야 합니다. 사전 문자열 포맷은 금지합니다.
- 런타임과 테스트 코드에서 `print()`는 금지하며, `tools/` 아래 운영 CLI만 예외로 둡니다.

---

## 4. 타입, 설정, 코드 복잡도

- 0바이트 `__init__.py`를 뺀 모든 Python 모듈 첫 줄에 `from __future__ import annotations`를 선언합니다.
- 도메인 열거형은 `StrEnum`을 씁니다. 워크스페이스 서비스 설정은 공통 베이스 클래스와 공통 Fail-Closed 검증기를 재사용하며, 독립 `ops-mcp`만 자체 설정을 유지합니다.
- 모든 Python 코드는 strict Mypy와 Ruff 보안 룰, 순환 복잡도 `C901 <= 15`를 통과해야 합니다.

---

## 5. 프론트엔드 Next.js 16, Nonce CSP, BFF 경계

- `frontend/web/`은 TypeScript strict, TanStack Query v5, Zod v4, Tailwind CSS v4, shadcn/ui 합성 패턴을 따르며, `frontend/web/openapi.json`에서 `frontend/web/src/lib/api/schema.d.ts` 타입을 자동 생성합니다.
- `dangerouslySetInnerHTML`, `innerHTML`, `outerHTML`, `insertAdjacentHTML`, `document.write` 같은 HTML 삽입과 `eval`, `new Function`, JSX 인라인 `style=` 속성을 금지합니다. `src/proxy.ts`의 요청별 Nonce CSP와 `next.config.ts` 전역 보안 헤더를 유지합니다.
- BFF 프록시 `frontend/web/src/lib/bff-proxy.ts`는 15 REST + 2 SSE 화이트리스트, 경로 순회 차단, 1 MiB 요청 상한, `redirect: "manual"`, `compress: false` 무버퍼 SSE를 강제합니다. 클라이언트가 연결을 끊으면 업스트림 요청도 즉시 취소합니다.
- 단방향 계층 의존성과 `features/*` 교차 import 금지는 `frontend/web/tests/static-integrity.test.ts`로 자동 검증합니다.

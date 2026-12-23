# 코드 및 런타임 불변식 (`docs/coding-conventions.md`)

> 계층별 코드 작성 기준과 런타임 불변식입니다.

---

## 1. 트랜잭션과 DB 리소스 소유권
- 트랜잭션은 `service.py`가 소유합니다. `repository.py`는 열린 세션만 받아 쿼리를 실행하고 `begin`/`commit`/`rollback`을 호출하지 않습니다.
- 작업 성격에 따라 리소스 주입 방식을 나눕니다.
  - 일반 CRUD 서비스: 요청 단위 세션으로 도메인 쓰기와 아웃박스 기록을 한 트랜잭션에 커밋합니다.
  - 외부 I/O가 있는 서비스·워커: 세션 팩토리로 DB 트랜잭션을 외부 I/O와 분리해 짧게 유지합니다.
  - ORM을 쓰지 않는 검색 서비스: 커넥션 풀을 직접 쓰고 모든 쿼리에 타임아웃을 겁니다.
  - 독립 MCP 서버: 읽기 전용 엔진만 주입받습니다.

---

## 2. 예외 처리 · Fail-Closed · 무재시도
- 서비스는 도메인 예외만 던지고, 전역 핸들러가 JSON(`{"code", "detail"}`)으로 바꿉니다. *(인증 가드와 스트리밍 진입 계층만 예외)*
- Fail-Closed 원칙:
  - 검색·ML·인프라 장애를 빈 결과로 숨기지 않고 장애 시그널이나 5xx로 돌려줍니다.
  - 잘못된 입력을 기본값으로 치환하지 않고 4xx로 거부합니다.
  - 운영 환경(`production`)에서 기본 시크릿이나 필수 토큰이 빠지면 기동 단계에서 바로 실패합니다.
- 앱 계층의 LLM·ML·웹훅 호출과 LiteLLM의 ML(`ops-embed`/`ops-rerank`)·타임아웃 경로는 자동 재시도 없이(`0`회) 실패시키고(`ops-chat` 비-타임아웃 429/5xx만 LiteLLM 게이트웨이에서 1회 재시도 후 폴백), 외부 HTTP 요청은 리다이렉트를 막아 SSRF를 방어합니다.

---

## 3. 구조화 로깅
- 런타임(`app/`, `mcp_server/`)과 `migrations/`의 모든 `logger.*` 호출은 lazy `%s` 포맷(사전 문자열 포맷 금지), 한국어 메시지, `extra={"event": "<snake_case>"}`를 지킵니다.
- 런타임과 테스트 코드에서는 `print()`를 금지합니다(`scripts/` 운영 CLI만 예외).

---

## 4. 타입 · 설정 · 코드 복잡도
- 0바이트 `__init__.py`를 제외한 모든 Python 모듈 최상단에 `from __future__ import annotations`를 선언합니다.
- 도메인 열거형은 `StrEnum`, 서비스 설정은 공통 설정 베이스 클래스와 공통 Fail-Closed 검증기를 재사용합니다.
- 모든 Python 코드는 strict Mypy와 Ruff(보안 룰, 순환 복잡도 `C901 <= 15`)를 통과해야 합니다.

---

## 5. 프론트엔드 무번들러 · 엄격 CSP
- `app/static/`은 번들러 없는 순수 ES Modules와 엄격한 CSP를 유지합니다.
- 위험한 HTML 삽입·동적 코드 실행과 인라인 `<script>`·`<style>`·`on*=`·`style=` 속성을 금지합니다.
- 모든 상대 ES Module import는 실제 파일로 해석되어야 하며, `views/`끼리 직접 import하지 않습니다.

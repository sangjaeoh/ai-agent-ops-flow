# HTTP API 계약 규격 (`docs/api-contract.md`)

> 클라이언트와 내부 HTTP 서비스 간 일관된 요청·응답·페이지네이션·에러 규격 정본입니다.
> 개별 엔드포인트 실행 흐름은 [`docs/flows.md`](flows.md)를 참고합니다.

---

## 1. 공통 요청 규격

- **바디 형식**: `Content-Type: application/json` (UTF-8), `snake_case`, 래퍼 없이 리소스 객체 직접 전송.
- **공통 부모 클래스 계층**:
  - 요청: `BaseRequest`(`extra="forbid"`, 문자열 NUL `\x00` 자동 차단) → `PageRequest`(`page`, `size`) · `CursorPageRequest`(`limit`, `cursor`; 필요 시 자식 클래스에서 `limit` 기본값·상한 오버라이드).
  - 응답: `BaseResponse`(`from_attributes=True`, `use_enum_values=True`) → `ListResponse[T]`(`items`) → `PageResponse[T]` · `CursorPageResponse[T]`.
- **엄격 검증 (Fail-Closed)**: 바디·쿼리 요청 모델 모두 `BaseRequest`를 상속해 정의되지 않은 오타 필드·쿼리 파라미터를 `422 validation_error`로 거부합니다. 모든 문자열에서 NUL(`\x00`) 문자를 차단합니다.
- **문자열 정제**: 식별자·제목·본문은 공백 trim 후 빈 문자열을 거부하고(`strip_non_blank`), 채팅 원문(`ChatStreamRequest.message`)은 공백만 있는 입력을 거부하되 앞뒤 공백·개행을 보존합니다(`require_non_blank`). `doc_code`는 URL 안전 ASCII 패턴(`[A-Za-z0-9][A-Za-z0-9._-]{0,31}`, `..` 금지)만 허용합니다.
- **공통 쿼리 이름**:
  - 일반 페이지네이션: `page` (`1..1000`, 기본 `1`), `size` (`1..100`, 기본 `20`)
  - 커서 페이지네이션: `limit` (`1..100`, 기본 `20`; `chat/history`는 `1..500`, 기본 `100`), `cursor` (불투명 토큰)
- **공통 헤더**:
  - 요청: `X-User-Id` (클라이언트 인증, 1..64 printable ASCII), `Authorization: Bearer <token>` (내부 서비스), `X-Trace-Id` (선택, 32자리 hex `^[0-9a-fA-F]{32}$`).
  - 응답: `X-Trace-Id` (항상, `500` 포함), `Retry-After: 5` (일시 장애 `503`), `WWW-Authenticate` (`401`: `X-User-Id realm="ops-flow"` 또는 `Bearer`), `Cache-Control: private, no-store` + `Vary: X-User-Id` (`/api/v1/*`, SSE `no-cache` 보존) / `Cache-Control: no-store` (`/v1/*`).
- **동시성 제어 (낙관적 락)**:
  - `PUT /api/v1/posts/{post_id}`: `version` 필수(`>= 1`).
  - `POST /api/v1/policies`: 선택 `expected_version` (`0` = 활성 규정 없음 전용, `>= 1` = 지정 활성 버전 개정 전용, `null` = 하위 호환 upsert).

---

## 2. 성공 응답 규격

전역 래퍼(`{"data": ...}`) 없이 HTTP 상태코드와 리소스 객체를 직접 반환하며, 최상위 JSON 배열(`[...]`)은 금지합니다.

- **단건 (`200 OK` / `201 Created`)**: 리소스 객체 직접 반환. 생성(`201`) 시 `Location` 헤더를 함께 반환합니다.
- **삭제 (`204 No Content`)**: 빈 본문.
- **목록 3종 분리**:

| 유형 | 스키마 | 응답 필드 | 적용 엔드포인트 |
| :--- | :--- | :--- | :--- |
| **소규모 전체 목록** | `ListResponse[T]` | `items` *(SQL 방어 상한 500)* | `GET /api/v1/departments`, `GET /api/v1/users` |
| **일반 페이지네이션** | `PageResponse[T]` | `items`, `page`, `size`, `total_items`, `total_pages`, `has_next`, `has_prev` | `GET /api/v1/posts`, `GET /api/v1/policies`, `GET /api/v1/rag/sync-status`, `GET /v1/sync-status` |
| **커서 페이지네이션** | `CursorPageResponse[T]` | `items`, `next_cursor`, `has_more` | `GET /api/v1/chat/threads`, `GET /api/v1/chat/history/{thread_id}` |

- **커서 토큰 규격 (`backend/ops/api/src/ops_api/core/cursor.py`)**: `<base64url(canonical_json)>.<base64url(hmac_sha256[:16])>` (ASCII, 최대 512자, 스코프 바인딩 포함). 빈 문자열·길이 초과·서명/스코프 불일치는 모두 `400 invalid_cursor`로 거부합니다.

---

## 3. 에러 응답 규격 (RFC 9457 Problem Details)

- **`Content-Type`**: `application/problem+json`
- **공통 필드 (`ProblemDetailResponse`)**: `type` (`urn:ops-flow:error:<code>`), `title`, `status`, `code`, `detail`, `instance` (`request.url.path`), `trace_id`, 선택적 `errors` (`422 validation_error`일 때만 `[{field, reason, message}]` 포함, 민감 `input`/`ctx` 미노출).
- **`400` vs `422` 경계**: 프로토콜·헤더·깨진 JSON(`bad_request`)·커서 오류(`invalid_cursor`)는 `400`, 유효한 JSON의 스키마·도메인 규칙 위반(`validation_error`, `invalid_department`)은 `422`.
- **공식 예외 2건**: `GET /ready` `503` (`ReadyResponse` 프로브 전용), 채팅 SSE `event: error` (`{"code", "message", "retryable", "partial"}`).

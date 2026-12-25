# HTTP API 계약 규격

> 개별 엔드포인트 실행 흐름은 [`docs/flows.md`](flows.md)에 있습니다.

---

## 1. 공통 요청 규격

요청과 응답은 모두 UTF-8 `application/json`, `snake_case`를 쓰며, `{"data": ...}` 같은 전역 래퍼 없이 리소스 객체를 바로 주고받습니다.

- **부모 클래스 계층**:
  - 요청 모델은 `BaseRequest`를 상속해 `extra="forbid"`로 정의되지 않은 오타 필드와 쿼리 파라미터를 `422 validation_error`로 거부하고, 모든 문자열의 NUL `\x00` 문자를 막습니다. 단, 커서 토큰 `cursor`는 오류 코드를 `400 invalid_cursor`로 통일하기 위해 `422` NUL 검사에서 뺍니다.
  - 페이징 요청은 `page`·`size`를 받는 `PageRequest`와 `limit`·`cursor`를 받는 `CursorPageRequest`로 나누며, 필요하면 자식 클래스에서 `limit` 기본값과 상한을 덮어씁니다.
  - 응답 모델은 `from_attributes=True`, `use_enum_values=True`가 켜진 `BaseResponse`에서 출발해 `items`를 담는 `ListResponse[T]`, `PageResponse[T]`, `CursorPageResponse[T]`로 확장합니다.
- **문자열 정제**:
  - 식별자, 제목, 본문은 `strip_non_blank`로 앞뒤 공백을 잘라낸 뒤 빈 문자열을 거부합니다.
  - 채팅 원문 `ChatStreamRequest.message`는 `require_non_blank`로 공백만 있는 입력을 막되 앞뒤 공백과 개행은 보존합니다.
  - `doc_code`는 `[A-Za-z0-9][A-Za-z0-9._-]{0,31}` 패턴의 URL 안전 ASCII만 허용하며 `..`를 금지합니다.
- **페이징 쿼리**:
  - 일반 페이징은 `page` 1..1000(기본 1)과 `size` 1..100(기본 20)을 씁니다.
  - 커서 페이징은 `limit` 1..100(기본 20)과 불투명 토큰 `cursor`를 쓰며, `chat/history`만 `limit` 1..500(기본 100)을 씁니다.
- **낙관적 락**:
  - `PUT /api/v1/posts/{post_id}`는 `version >= 1`이 필수입니다.
  - `POST /api/v1/policies`의 선택 필드 `expected_version`은 `0`이면 활성 규정이 없을 때만, `>= 1`이면 지정한 활성 버전을 개정할 때만 통과하며, 생략하거나 `null`이면 일반 upsert로 동작합니다.

### 공통 헤더

| 구분 | 헤더 | 규격 |
| :--- | :--- | :--- |
| 요청 | `X-User-Id` | 클라이언트 인증. 제어문자를 뺀 1..64자 printable 문자 |
| 요청 | `Authorization` | 내부 서비스 호출용 `Bearer <token>` |
| 요청 | `X-Trace-Id` | 선택. 32자리 hex `^[0-9a-fA-F]{32}$` |
| 응답 | `X-Trace-Id` | `500`을 포함한 모든 응답에 항상 반환 |
| 응답 | `Retry-After` | 일시 장애 `503`에 `5` 반환 |
| 응답 | `WWW-Authenticate` | `401`에 `X-User-Id realm="ops-flow"` 또는 `Bearer` 반환 |
| 응답 | `Cache-Control` / `Vary` | `/api/v1/*`는 `private, no-store`와 `Vary: X-User-Id` 반환, SSE는 `no-cache` 유지. `/v1/*`는 `no-store` |

---

## 2. 성공 응답 규격

최상위 JSON 배열 `[...]`은 금지합니다. 단건 `200`/`201`은 리소스 객체를 그대로 반환하고 `201`에는 `Location` 헤더를 붙입니다. 삭제 `204`는 빈 본문으로 응답합니다.

| 목록 유형 | 스키마 | 응답 필드 | 적용 엔드포인트 |
| :--- | :--- | :--- | :--- |
| **소규모 전체 목록** | `ListResponse[T]` | `items`, SQL 방어 상한 500 | `GET /api/v1/departments`, `GET /api/v1/users` |
| **일반 페이지네이션** | `PageResponse[T]` | `items`, `page`, `size`, `total_items`, `total_pages`, `has_next`, `has_prev` | `GET /api/v1/posts`, `GET /api/v1/policies`, `GET /api/v1/rag/sync-status`, `GET /v1/sync-status` |
| **커서 페이지네이션** | `CursorPageResponse[T]` | `items`, `next_cursor`, `has_more` | `GET /api/v1/chat/threads`, `GET /api/v1/chat/history/{thread_id}` |

커서 토큰은 `backend/ops/api/src/ops_api/core/cursor.py`에서 `<base64url(canonical_json)>.<base64url(hmac_sha256[:16])>` 형식으로 발급합니다. ASCII 최대 512자이며 엔드포인트와 소유자 스코프가 묶여 있어, 빈 문자열·길이 초과·서명 불일치·스코프 불일치는 모두 `400 invalid_cursor`로 거부합니다.

---

## 3. 에러 응답 규격 — RFC 9457

모든 HTTP 오류는 `Content-Type: application/problem+json`으로 `ProblemDetailResponse`를 반환합니다.

- **공통 필드**: `type`은 `urn:ops-flow:error:<code>`, `instance`는 `request.url.path`를 담으며, `title`, `status`, `code`, `detail`, `trace_id`를 함께 반환합니다.
- **검증 오류 상세**: `422 validation_error`일 때만 `[{field, reason, message}]` 형식의 `errors` 배열을 붙이고, 민감한 `input`과 `ctx`는 노출하지 않습니다.
- **`400`과 `422` 구분**: 프로토콜·헤더 오류, 깨진 JSON `bad_request`, 커서 오류 `invalid_cursor`는 `400`입니다. 유효한 JSON이 스키마나 도메인 규칙을 어기면 `422`로 `validation_error`나 `invalid_department`를 응답합니다.
- **공식 예외 2건**: `GET /ready`의 `503`은 프로브 전용 `ReadyResponse`를, 채팅 SSE 오류는 `{"code", "message", "retryable", "partial"}` 페이로드의 `event: error`를 반환합니다.

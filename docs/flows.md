# API 및 데이터 흐름 (`docs/flows.md`)

- **공통 오류**: RFC 9457 `application/problem+json`(`ProblemDetailResponse`) · 구문/커서 오류 `400` · 입력 검증 실패 `422` · DB 풀 고갈 `503` · 상세 규격은 [`docs/api-contract.md`](api-contract.md) 및 Swagger(`/docs`) 참고.
- **계층**: `ROUTER`(라우터·SSE·MCP 진입) · `SERVICE`(유스케이스·트랜잭션) · `DOMAIN`(순수 규칙·청킹·Kiwi) · `REPO`(DB·체크포인터·뷰) · `AGENT`(LangGraph) · `INFRA`(Redis·RabbitMQ·LiteLLM·httpx·FastMCP)
- **표기**: 빈 레일은 직전 계층 유지 · `조건 → 결과`는 분기·조기 종료 · `↳`는 공통 흐름 호출

---

## 1. Ops

### 1.1 `directory`

#### `GET /api/v1/departments` — 활성 부서 목록 조회
- 인증: `X-User-Id` (`ACTIVE`)
- 응답: `200 DepartmentListResponse` (`ListResponse[DepartmentItem]`)

```text
ROUTER  | 단명 세션 사용자 조회 (형식 오류 400 · 미등록 401 · 비활성 403)
SERVICE | 단명 세션 열기:
REPO    |   DB 활성 부서 목록 조회 (is_active = TRUE, dept_code ASC, 상한 500)
ROUTER  | 200 반환
```

#### `GET /api/v1/users/me` — 현재 사용자 프로필 조회
- 인증: `X-User-Id` (`ACTIVE`)
- 응답: `200 CurrentUserResponse`

```text
ROUTER  | 단명 세션 사용자 조회 (형식 오류 400 · 미등록 401 · 비활성 403)
SERVICE | 단명 세션 열기:
REPO    |   현재 사용자 디렉터리 항목 조회 (ACTIVE 직원 LEFT JOIN)
SERVICE |     없음 → 404
        |   운영 환경 여부로 switching_enabled 계산
ROUTER  | 200 반환
```

#### `GET /api/v1/users` — 사용자 목록 조회
- 인증: `X-User-Id` (`ACTIVE`)
- 응답: `200 UserListResponse` (`ListResponse[UserDirectoryItem]`)

```text
ROUTER  | 단명 세션 사용자 조회 (형식 오류 400 · 미등록 401 · 비활성 403)
SERVICE | 운영 환경(production)이면 목록 조회 생략 후 빈 items 반환
        | 단명 세션 열기:
REPO    |   활성 사용자 목록 조회 (ACTIVE 직원 LEFT JOIN, 상한 500)
ROUTER  | 200 반환
```

---

### 1.2 `posts`

#### `GET /api/v1/posts` — 게시글 목록 조회 (일반 페이지네이션)
- 입력: `category`, `page`, `size`
- 응답: `200 PostPageResponse` (`PageResponse[PostResponse]`)

```text
SERVICE | 단명 읽기 스냅샷 트랜잭션 (REPEATABLE READ READ ONLY):
REPO    |   DB 활성 게시글 총 건수 조회 (deleted_at IS NULL)
SERVICE |   건수 0 또는 offset >= 총 건수 → 행 조회 생략
REPO    |   DB 활성 게시글 페이지 조회 (departments JOIN, id DESC, OFFSET/LIMIT)
ROUTER  | 200 반환
```

#### `GET /api/v1/posts/{post_id}` — 게시글 단건 조회
- 입력: `post_id`
- 응답: `200 PostResponse`

```text
SERVICE | 단명 세션 열기:
REPO    |   DB 활성 게시글 단건 조회 (deleted_at IS NULL, departments JOIN)
SERVICE |     없음 → 404
ROUTER  | 200 반환
```

#### `POST /api/v1/posts` — 게시글 생성
- 인증: `X-User-Id` (`OPERATOR`)
- 입력: `PostCreateRequest`
- 응답: `201 PostResponse` (`Location: /api/v1/posts/{id}`)

```text
ROUTER  | 단명 세션 사용자 조회 · OPERATOR 권한 확인 (미등록 401 · 비활성 또는 비운영자 403)
SERVICE | DB 트랜잭션:
REPO    |   활성 부서 조회 (dept_code, is_active = TRUE)
SERVICE |     없음 → 422 invalid_department
        |   부서 한글명 기반 본문 해시 계산 · 이벤트 크기 상한 초과 → 413
REPO    |   게시글 저장 (UUIDv7 PK · 작성자 FK 기록)
        |   아웃박스 생성 (UPSERT · DB DEFAULT NOW)
ROUTER  | 201 반환
```

#### `PUT /api/v1/posts/{post_id}` — 게시글 수정
- 인증: `X-User-Id` (`OPERATOR`)
- 입력: `post_id`, `PostUpdateRequest`
- 응답: `200 PostResponse`

```text
ROUTER  | 단명 세션 사용자 조회 · OPERATOR 권한 확인 (미등록 401 · 비활성 또는 비운영자 403)
SERVICE | DB 트랜잭션:
REPO    |   활성 게시글 조회 (deleted_at IS NULL, 무락)
SERVICE |     없음 → 404
        |   요청 버전 != DB 버전 → 409 version_conflict
REPO    |   부서 변경 지정 시 활성 부서 조회 (미지정 시 기존 부서 유지)
SERVICE |     미존재 또는 비활성 부서 → 422 invalid_department
        |   부서 한글명 기반 본문 해시 계산 · 이벤트 크기 상한 초과 → 413
REPO    |   조건부 UPDATE + 버전 증가 + 수정자 FK 갱신 (PG 행 락 획득)
SERVICE |   if 갱신 0건 (동시 경합):
REPO    |     활성 게시글 존재 재확인 (deleted_at IS NULL)
SERVICE |       없음 → 404
        |       있음 → 409 version_conflict
REPO    |   아웃박스 생성 (UPSERT · DB DEFAULT NOW)
ROUTER  | 200 반환
```

#### `DELETE /api/v1/posts/{post_id}` — 게시글 삭제
- 인증: `X-User-Id` (`OPERATOR`)
- 입력: `post_id`
- 응답: `204`

```text
ROUTER  | 단명 세션 사용자 조회 · OPERATOR 권한 확인 (미등록 401 · 비활성 또는 비운영자 403)
SERVICE | DB 트랜잭션:
REPO    |   활성 게시글 소프트 삭제 (deleted_at = NOW, version 유지)
        |     없음 → 404
        |   아웃박스 생성 (DELETE · payload_json NULL)
ROUTER  | 204 반환
```

---

### 1.3 `policies`

#### `GET /api/v1/policies` — 규정 목록 조회 (일반 페이지네이션)
- 입력: `page`, `size`
- 응답: `200 PolicyPageResponse` (`PageResponse[PolicyResponse]`)

```text
SERVICE | 단명 읽기 스냅샷 트랜잭션 (REPEATABLE READ READ ONLY):
REPO    |   DB 활성 규정 총 건수 조회 (current_version IS NOT NULL)
SERVICE |   건수 0 또는 offset >= 총 건수 → 행 조회 생략
REPO    |   DB 활성 규정 페이지 조회 (policies + policy_revisions JOIN, doc_code ASC, OFFSET/LIMIT)
ROUTER  | 200 반환
```

#### `GET /api/v1/policies/{doc_code}` — 규정 단건 조회
- 입력: `doc_code` (URL 안전 ASCII)
- 응답: `200 PolicyResponse`

```text
ROUTER  | 경로 파라미터 doc_code URL 안전 검증 (오류 422)
SERVICE | 단명 세션 열기:
REPO    |   DB 활성 규정 단건 조회 (current_version IS NOT NULL, revisions JOIN)
SERVICE |     없음 → 404
ROUTER  | 200 반환
```

#### `POST /api/v1/policies` — 규정 생성 · 개정
- 인증: `X-User-Id` (`OPERATOR`)
- 입력: `PolicyCreateRequest` (선택 `expected_version`: `None` upsert · `0` 비활성 재활성화/최초 생성 · `>=1` 지정 버전 개정)
- 응답: `201 PolicyResponse` (`Location: /api/v1/policies/{doc_code}`)

```text
ROUTER  | 단명 세션 사용자 조회 · OPERATOR 권한 확인 (미등록 401 · 비활성 또는 비운영자 403)
SERVICE | 본문 크기 상한 초과 → 413
        | 본문 해시 계산 · 시행일 기본값 보정

SERVICE | DB 트랜잭션 (0-SAVEPOINT 행 락 직렬화):
        |   if expected_version == 0 (활성 규정 없음 전용):
REPO    |     비활성 행 재활성화 시도 (current_version IS NULL, UPDATE RETURNING)
SERVICE |     0건이면:
REPO    |       ops.policies 투기적 최초 삽입 (ON CONFLICT DO NOTHING RETURNING)
SERVICE |         0건 (이미 활성 또는 경합 패자) → 409 version_conflict
        |   elif expected_version >= 1 (지정 버전 개정):
REPO    |     조건부 버전 증가 (current_version = expected_version, UPDATE RETURNING)
SERVICE |     0건이면 활성 규정 존재 재확인:
        |       없음 → 404
        |       있음 → 409 version_conflict
        |   else (expected_version 미지정 upsert):
REPO    |     ops.policies 기존 규정 버전 원자적 증가 (doc_code, UPDATE RETURNING)
SERVICE |     0건이면:
REPO    |       ops.policies 투기적 최초 삽입 (ON CONFLICT DO NOTHING RETURNING)
SERVICE |         0건 (동시 경합 패자) → 409 version_conflict
REPO    |   ops.policy_revisions 새 리비전 삽입
        |   아웃박스 생성 (UPSERT · DB DEFAULT NOW)
ROUTER  | 201 반환 (Location 헤더 포함)
```

#### `DELETE /api/v1/policies/{doc_code}` — 규정 비활성화
- 인증: `X-User-Id` (`OPERATOR`)
- 입력: `doc_code` (URL 안전 ASCII)
- 응답: `204`

```text
ROUTER  | 경로 파라미터 doc_code URL 안전 검증 (오류 422)
        | 단명 세션 사용자 조회 · OPERATOR 권한 확인 (미등록 401 · 비활성 또는 비운영자 403)
SERVICE | DB 트랜잭션:
REPO    |   ops.policies 활성 행 잠금 조회 (doc_code, current_version IS NOT NULL, FOR NO KEY UPDATE)
SERVICE |     없음 → 404
REPO    |   ops.policies 비활성화 (current_version = NULL, latest_version 유지)
        |   아웃박스 생성 (DELETE · source_version = 비활성화 직전 current_version)
ROUTER  | 204 반환
```

---

### 1.4 `chat`

#### `POST /api/v1/chat/stream` — AI 채팅 시작
- 인증: `X-User-Id` (`ACTIVE`)
- 입력: `ChatStreamRequest` (`thread_id: UUID | None`)
- 응답: `200 SSE`

```text
# 1. 요청 · 소유자 사전 검증
ROUTER  | 서버 종료 드레인 중 → 503 server_draining
        | 단명 세션 사용자 조회 (형식 오류 400 · 미등록 401 · 비활성 403)
SERVICE | thread_id UUID 소문자 정규화 (미지정 시 새 UUIDv7 발급)
REPO    | 기존 스레드면 DB 체크포인트 · ops.chat_threads 소유자 선확인
SERVICE |   소유자 불일치 → 403

# 2. 분산 락 획득
INFRA   | Redis 분산 락 획득 (Lua CAS, 정규화 thread_id 단위)
        |   Redis 장애 → 503 lock_backend_unavailable
        |   이미 실행 중 → 409 thread_locked

# 3. 상태 재검증 · 스트림 시작
        | try:
REPO    |   락 안에서 DB 체크포인트 · ops.chat_threads 소유자 재조회
SERVICE |   소유자 불일치 → 403
        |   LangGraph 체크포인트에 HITL(사용자 쓰기 승인) 대기 중 → 409 hitl_state_conflict
        |   DB 트랜잭션:
REPO    |     DB 스레드 마스터 UPSERT (user_id UUID FK · updated_at 단조 갱신)
SERVICE |       타인 소유 충돌 → 403
REPO    |     DB 사용자 메시지 감사 로그 저장 (UUIDv7 PK · turn_id UUIDv7)
ROUTER  |   SSE 스트림 시작
AGENT   |     ↳ 에이전트 실행 루프 (처음부터)
        | finally:
INFRA   |   Redis 분산 락 해제 (Lua CAS owner 검증)
```
상세 흐름: [에이전트 실행 루프](#에이전트-실행-루프)

#### `POST /api/v1/chat/resume` — HITL 쓰기 승인 · 거절 재개
- 인증: `X-User-Id` (`ACTIVE`)
- 입력: `ChatResumeRequest` (`thread_id: UUID`)
- 응답: `200 SSE`

```text
# 1. 요청 · 소유자 사전 검증
ROUTER  | 서버 종료 드레인 중 → 503 server_draining
        | 단명 세션 사용자 조회 (형식 오류 400 · 미등록 401 · 비활성 403)
SERVICE | LangGraph 체크포인터 미설정 → 409 hitl_state_conflict
        | thread_id UUID 소문자 정규화
REPO    | ops.chat_threads 소유자 선확인 (존재 여부보다 먼저 검사)
SERVICE |   소유자 불일치 → 403
REPO    | DB 체크포인트 조회
SERVICE |   체크포인트 없음 · 스레드 소유자 있음 → 409 hitl_state_conflict
        |   체크포인트 없음 · 스레드 소유자 없음 → 404
        |   소유자 불일치 → 403

# 2. 분산 락 획득
INFRA   | Redis 분산 락 획득 (Lua CAS, 정규화 thread_id 단위)
        |   Redis 장애 → 503 lock_backend_unavailable
        |   이미 실행 중 → 409 thread_locked

# 3. 승인 확인 · 스트림 재개
        | try:
REPO    |   락 안에서 DB 체크포인트 · ops.chat_threads 소유자 재조회
SERVICE |   소유자 불일치 → 403
        |   대기 승인 없음 또는 승인 ID 불일치 → 409 hitl_state_conflict
        |   DB 트랜잭션:
REPO    |     DB 스레드 마스터 UPSERT (체크포인트 제목 보정 · updated_at 단조 갱신)
SERVICE |       타인 소유 충돌 → 403
ROUTER  |   SSE 스트림 재개 (LangGraph Command(resume))
AGENT   |     ↳ 에이전트 실행 루프 (승인 대기 지점부터)
        | finally:
INFRA   |   Redis 분산 락 해제 (Lua CAS owner 검증)
```
상세 흐름: [에이전트 실행 루프](#에이전트-실행-루프)

#### 에이전트 실행 루프
```text
AGENT   | LangGraph 턴 상태 초기화 (user_id, user_key, emp_code, employment_status 바인딩)

        | loop:
AGENT   |   최근 8턴 윈도우 구성 (이전 RAG 장애 시 검색 도구 제외, 거절 후 도구 제외)
INFRA   |   LiteLLM(ops-chat) 호출

        |   if 도구 호출 없음 or 반복 상한 도달 or 이미 거절됨 or RAG 장애 후 검색 재호출:
AGENT   |     미실행 도구 호출이 남았으면 제거 후 LiteLLM 도구 없이 폴백 생성
ROUTER  |     SSE token 송신 (sources는 4필드 투영)
SERVICE |     DB 트랜잭션:
REPO    |       DB 스레드 마스터 updated_at 단조 갱신 (소유자 일치 검증)
        |       DB 어시스턴트 감사 로그 저장 (8필드 AuditSourceSnapshot 지문 포함)
        |         갱신 · 저장 실패 → SSE error 송신 후 종료
ROUTER  |     SSE done 송신 후 종료

        |   if 읽기 도구 있음:
        |     parallel (asyncio.gather):
INFRA   |       knowledge-api 검색 호출 (LLM 프롬프트는 UUID 대신 display_ref 노출)
        |         연결 실패 → RAG_SERVICE_UNAVAILABLE 기록 (Fail-Closed)
AGENT   |       get_employee_profile 비직원 또는 퇴사자면 MCP 호출 생략 후 employee_profile_unavailable 반환
INFRA   |       그 외 FastMCP 읽기 도구 호출
AGENT   |     근거 문서 병합 · 반복 횟수 증가
        |     대기 쓰기 도구 없거나 반복 상한 도달 → continue

        |   if 쓰기 도구 있음:
AGENT   |     쓰기 도구 1건 꺼내 LangGraph interrupt 정지
REPO    |     DB 체크포인트 저장
ROUTER  |     SSE approval_required 송신
INFRA   |     Redis 락 해제 후 /chat/resume 대기

        |     // 승인 대기 지점 재개 (/chat/resume)
        |     if 사용자 거절:
AGENT   |       거절 기록 · 남은 쓰기 호출 전부 취소 → continue
        |     if 사용자 승인:
INFRA   |       승인 ID를 SHA-256 멱등키로 FastMCP 쓰기 1회 실행 (재시도 0회)
AGENT   |       남은 쓰기 도구 있고 반복 상한 미만 → 다음 쓰기 도구 반복
        |       그 외 → continue
```

SSE 이벤트: `status`(노드 전환) · `sources`(RAG 근거) · `token`(답변 조각) · `approval_required`(승인 대기) · `done`(완료) · `error`(오류)

#### `GET /api/v1/chat/threads` — 최근 대화 스레드 목록 조회 (커서 페이지네이션)
- 인증: `X-User-Id` (`ACTIVE`)
- 입력: `limit`, `cursor`
- 응답: `200 ChatThreadListResponse` (`CursorPageResponse[ChatThreadItem]`)

```text
ROUTER  | 단명 세션 사용자 조회 (형식 오류 400 · 미등록 401 · 비활성 403)
SERVICE | DB 세션 팩토리 미초기화 → 503 service_unavailable
        | cursor 지정 시 HMAC 서명 · 소유자 스코프 검증 (오류 400 invalid_cursor)
REPO    | DB 본인 스레드 limit+1건 조회 (user_id, updated_at DESC, id DESC, 커서 키셋 적용)
SERVICE | has_more 판정 및 마지막 행 기준 next_cursor 발급
ROUTER  | 200 반환
```

#### `GET /api/v1/chat/history/{thread_id}` — 대화 이력 조회 (커서 페이지네이션)
- 인증: `X-User-Id` (`ACTIVE`)
- 입력: `thread_id: UUID`, `limit`, `cursor`
- 응답: `200 ChatHistoryResponse` (`CursorPageResponse[ChatHistoryItem]` + `thread_id`)

```text
ROUTER  | 단명 세션 사용자 조회 (형식 오류 400 · 미등록 401 · 비활성 403)
SERVICE | thread_id UUID 소문자 정규화
REPO    | ops.chat_threads 소유자 조회 · 체크포인트 존재 조회
SERVICE | 둘 다 없음 → 404
        | 소유자 불일치 → 403
        | cursor 지정 시 HMAC 서명 · 스레드 소유자 스코프 검증 (오류 400 invalid_cursor)
REPO    | DB 감사 로그 limit+1건 조회 (created_at DESC, id DESC, 커서 키셋 적용)
SERVICE | DESC 슬라이스 마지막 행 기준 next_cursor 발급 후 시간순 + user 우선 타이브레이킹 정렬
ROUTER  | 200 반환
```

---

### 1.5 `rag`

#### `GET /api/v1/rag/sync-status` — RAG 동기화 상태 조회 (일반 페이지네이션)
- 입력: `status` (`all` | `issues`), `page`, `size`
- 응답: `200 RagSyncStatusResponse` (`PageResponse[SourceSyncStateSummary]` + 집계)

```text
REPO    | DB 아웃박스 2-분기 부분 인덱스 집계 (PENDING/PUBLISHING + DEAD_LETTER)
INFRA   | httpx로 knowledge-api GET /v1/sync-status 호출 (status, page, size 전달)
        |   연결 불가 → ops 집계 + knowledge_status="unavailable" + 빈 페이지로 200 반환
SERVICE | ops 집계와 worker_counts · serving_counts · 페이지 메타 병합
ROUTER  | 200 반환
```

---

### 1.6 `system`

#### `GET /health` — 생존 확인
- 응답: `200 HealthResponse`

```text
ROUTER  | 서비스명과 함께 즉시 200 반환
```

#### `GET /ready` — 준비 확인
- 응답: `200 ReadyResponse`

```text
ROUTER  | ops DB 상태 확인
        |   서버 드레인 중 또는 DB 상태 확인 실패 → 503
        | 200 반환
```

#### `GET /metrics` — Prometheus 지표 조회
- 응답: `200 text/plain`

```text
ROUTER  | 격리 CollectorRegistry 지표 렌더링 후 200 반환
```

---

### 1.7 `outbox-publisher` (백그라운드 워커)

#### 아웃박스 폴링 · 발행
```text
# 1. 단일 CTE 배치 선점 · 만료 회수
SERVICE | DB 트랜잭션:
REPO    |   단일 CTE claim_outbox_batch 실행 (DB NOW 기준 available_at <= NOW, FOR UPDATE SKIP LOCKED)
        |     만료 행 재선점(retry_count + 1) · 한도 초과 만료 행 DEAD_LETTER 동시 확정
SERVICE |   만료 DEAD_LETTER 행 건별 에러 로그 기록

# 2. 건별 발행 · 상태 확정
        | for job in 선점 배치:
        |   if 종료 시그널 수신:
REPO    |     남은 배치 점유 반납 (available_at = NOW, lock_token = NULL) 후 중단
        |   if 페이로드 검증 실패 또는 크기 상한 초과:
REPO    |     DB DEAD_LETTER 기록 → continue
INFRA   |   RabbitMQ 발행 (UPSERT는 upsert Quorum 큐, DELETE는 delete Quorum 큐)
        |     if 브로커 장애:
REPO    |       재시도 한도 초과 → DB DEAD_LETTER 기록
        |       한도 미만 → DB NOW 기준 지수 백오프 available_at 예약
        |       남은 배치 점유 즉시 반납 (독립 예외 격리 로깅)
SERVICE |       배치 중단 후 백오프 대기
REPO    |   DB 아웃박스 PUBLISHED 확정 · 페이로드 비움 (lock_token = NULL)
```

---

## 2. Knowledge

### 2.1 `search`

#### `POST /v1/search` — 하이브리드 RAG 검색
- 인증: `Bearer INTERNAL_API_TOKEN`
- 입력: `SearchRequest`
- 응답: `200 SearchResponse`

```text
# 1. 요청 검증 · 타임아웃 경계
ROUTER  | 내부 토큰 불일치 → 401
SERVICE | 평가 모드 비활성 and mode != hybrid_rerank → 403
        | 빈 질의 → 200 반환 (NO_RELEVANT_DOCUMENTS)
        | 이하 전체 검색 타임아웃 적용
        |   시간 초과 → 503 ml_service_unavailable

# 2. 기본 검색 경로
        | if mode == hybrid_rerank:
        |   parallel (asyncio.gather):
INFRA   |     LiteLLM/Infinity 질의 임베딩 (HalfVector 변환)
DOMAIN  |     Kiwi 형태소 분석 (tsquery 생성)
SERVICE |   단명 DB 읽기 트랜잭션 (REPEATABLE READ READ ONLY · 타임아웃 · hnsw.iterative_scan):
REPO    |     벡터 채널 후보 ID·유사도 조회 (rag_chunks halfvec HNSW, NaN 제거)
        |     tsquery가 있으면 형태소 채널 후보 ID·점수 조회 (rag_chunks tsv_content GIN)
SERVICE |     앱 계층 2채널 RRF 순위 융합 (상위 candidate_limit 선정)
        |       후보 없음 → 200 반환 (NO_RELEVANT_DOCUMENTS)
REPO    |     최종 후보 ID만 rag_chunks · source_documents 명시 컬럼 조회 (raw_body 제외)
SERVICE |   리랭킹 잔여 시간 부족 → 503 ml_service_unavailable
INFRA   |   LiteLLM/Infinity Cross-Encoder 리랭킹 (재시도 0회)
        |     실패 → 503 ml_service_unavailable
SERVICE |   점수 임계치 필터 (content_hash 포함 SearchItem 조립)
        |     통과 없음 → 200 반환 (NO_RELEVANT_DOCUMENTS)
ROUTER  |   200 반환 (OK)

# 3. 평가 모드 전용 경로
        | elif mode == vector:
INFRA   |   LiteLLM/Infinity 질의 임베딩 (HalfVector 변환)
SERVICE |   단명 DB 읽기 트랜잭션 (REPEATABLE READ READ ONLY · 타임아웃 · hnsw.iterative_scan):
REPO    |     벡터 채널 후보 ID·유사도 조회 (rag_chunks halfvec HNSW, NaN 제거)
SERVICE |     유사도 임계치 필터 및 상위 top_k 선정
        |       통과 없음 → 200 반환 (NO_RELEVANT_DOCUMENTS)
REPO    |     선정 ID만 rag_chunks · source_documents 명시 컬럼 조회 (raw_body 제외)
ROUTER  |   200 반환

        | elif mode == lexical:
DOMAIN  |   Kiwi 형태소 분석 (tsquery 생성)
        |     토큰 없음 → 200 반환 (NO_RELEVANT_DOCUMENTS)
SERVICE |   단명 DB 읽기 트랜잭션 (REPEATABLE READ READ ONLY · 타임아웃):
REPO    |     형태소 채널 후보 ID·점수 조회 (rag_chunks tsv_content GIN)
SERVICE |     앱 계층 RRF 점수 부여 및 상위 top_k 선정
        |       후보 없음 → 200 반환 (NO_RELEVANT_DOCUMENTS)
REPO    |     선정 ID만 rag_chunks · source_documents 명시 컬럼 조회 (raw_body 제외)
ROUTER  |   200 반환
```

---

### 2.2 `sync`

#### `GET /v1/sync-status` — 색인 워커 상태 조회 (일반 페이지네이션)
- 인증: `Bearer INTERNAL_API_TOKEN`
- 입력: `status` (`all` | `issues`), `page`, `size`
- 응답: `200 KnowledgeSyncStatusResponse` (`PageResponse[SourceSyncStateSummary]` + 집계)

```text
ROUTER  | 내부 토큰 불일치 → 401 (WWW-Authenticate: Bearer)
SERVICE | 단명 DB 읽기 트랜잭션 (REPEATABLE READ READ ONLY · 타임아웃):
REPO    |   source_documents 명시 컬럼 집계 (worker_counts · serving_counts) 및 total_items 산출
SERVICE |   건수 0 또는 offset >= total_items → 행 조회 생략
REPO    |   source_documents 페이지 조회 (raw_body 제외, status=issues 시 FAILED/DEAD_LETTER 필터, OFFSET/LIMIT)
SERVICE | 오류 코드 표준 목록으로 정규화 · 페이지 메타 계산
ROUTER  | 200 반환
```

---

### 2.3 `system`

#### `GET /health` — 생존 확인
- 응답: `200 RetrievalHealthResponse`

```text
ROUTER  | 서비스명과 함께 즉시 200 반환
```

#### `GET /ready` — 준비 확인
- 응답: `200 RetrievalReadyResponse`

```text
ROUTER  | knowledge DB 상태 확인
        |   실패 → 503
        | 200 반환
```

---

### 2.4 `index-worker` (백그라운드 워커)

#### `rag.index.upsert` 소비 — 문서 색인 생성 · 수정
```text
# 1. 메시지 수신 · 사전 필터
INFRA   | RabbitMQ upsert Quorum 큐 수신
SERVICE | 페이로드 검증 (BOARD_POST department_name·category 누락 포함)
        |   if 누락 또는 형식 오류:
REPO    |     단일 앵커 행 락 획득 후 DB DEAD_LETTER 기록
INFRA   |     RabbitMQ DLQ 이관 · ACK 후 종료
REPO    | 서빙 워터마크 조회 (serving_version, serving_op_rank)
        |   if 이벤트 버전 <= 서빙 워터마크:
INFRA   |     임베딩 생략 · RabbitMQ ACK 후 종료

# 2. 전처리 · 임베딩 (트랜잭션 밖)
DOMAIN  | ThreadPoolExecutor(CPU 풀)로 청킹 · Kiwi 형태소 분석
INFRA   |   종료 시그널 → RabbitMQ requeue
INFRA   | LiteLLM/Infinity 마이크로 배치 임베딩
        |   종료 시그널 → RabbitMQ requeue
        |   if 실패:
REPO    |     단일 앵커 행 락 획득 후 시도 축 FAILED 기록 (DEAD_LETTER 강등 금지 · 서빙 축 유지)
INFRA   |     RabbitMQ retry 큐 이관 후 종료

# 3. DB 직렬 반영 · 완료
SERVICE | DB 직렬 트랜잭션:
REPO    |   source_documents Fast-Path 단일 앵커 행 락 (SELECT FOR UPDATE, 0건 시 INSERT ON CONFLICT DO NOTHING 후 재조회)
        |   서빙 워터마크 재확인
        |     구버전 → 트랜잭션 종료 (반영 생략)
        |   기존 rag_chunks 물리 DELETE 후 새 halfvec(1024) 청크 배치 INSERT
        |   source_documents 서빙 축 ACTIVE · raw_body 갱신 (시도 축은 최신 이상일 때만 조건부 SYNCED)
INFRA   | RabbitMQ ACK
```

#### `rag.index.delete` 소비 — 문서 색인 삭제
```text
INFRA   | RabbitMQ delete Quorum 큐 수신 (ML 호출 없음)

SERVICE | DB 직렬 트랜잭션:
REPO    |   source_documents Fast-Path 단일 앵커 행 락 (SELECT FOR UPDATE, 0건 시 INSERT ON CONFLICT DO NOTHING 후 재조회)
        |   서빙 워터마크 재확인
        |     구버전 → 트랜잭션 종료 (반영 생략)
        |   기존 rag_chunks 물리 DELETE
        |   source_documents 서빙 축 DELETED · raw_body NULL 파기 (시도 축은 최신 이상일 때만 조건부 SYNCED)

INFRA   | RabbitMQ ACK
```

---

## 3. MCP

### 3.1 `tools` (`POST /mcp` · FastMCP Streamable HTTP)

#### `get_employee_profile` — 직원 프로필 조회
- 인증: `Bearer MCP_API_TOKEN`
- 입력: 없음 (호출 측 에이전트가 요청자 활성 직원의 `emp_code`를 강제 주입)
- 응답: 프로필 객체

```text
ROUTER  | 토큰 불일치 → 401
REPO    | 읽기 전용 DB VIEW(mcp_readonly, ACTIVE 직원 allowlist)에서 본인 직원 프로필 조회
        |   없음 → EMPLOYEE_NOT_FOUND 반환
ROUTER  | 프로필 반환
```

#### `get_board_stats` — 게시판 통계 조회
- 인증: `Bearer MCP_API_TOKEN`
- 입력: `days`, `category`
- 응답: 통계 객체

```text
ROUTER  | 토큰 불일치 → 401
SERVICE | 기간(1~365일) · 허용 카테고리 검증
        |   범위·형식 오류 → 거부
REPO    | 읽기 전용 DB VIEW(mcp_readonly)에서 기간·카테고리별 통계 · 최근 제목 집계
ROUTER  | 통계 반환
```

#### `list_active_policies` — 규정 목록 조회
- 인증: `Bearer MCP_API_TOKEN`
- 응답: 활성 규정 목록

```text
ROUTER  | 토큰 불일치 → 401
REPO    | 읽기 전용 DB VIEW(mcp_readonly)에서 활성 규정 목록 조회
ROUTER  | 목록 반환
```

#### `get_kr_holidays_and_workdays` — 한국 공휴일 · 영업일 조회
- 인증: `Bearer MCP_API_TOKEN`
- 입력: `start_date`, `end_date`
- 응답: 공휴일·영업일 객체

```text
ROUTER  | 토큰 불일치 → 401
SERVICE | 날짜 형식 · 기간(최대 366일) 검증
        |   오류 → 거부
INFRA   | 연도별 httpx로 Nager.Date 외부 API 조회 (리다이렉트 차단)
        |   실패·오류 → 로컬 공휴일 JSON 폴백 사용
SERVICE | 주말 · 공휴일 · 영업일 수 계산
ROUTER  | 공휴일·영업일 반환
```

#### `send_team_webhook` — 팀 웹훅 알림 발송 (HITL 쓰기)
- 인증: `Bearer MCP_API_TOKEN`
- 입력: `channel_key`, `title`, `message`, `idempotency_key`
- 응답: 발송 결과

```text
ROUTER  | 토큰 불일치 → 401
SERVICE | 허용 채널 allowlist · 입력 형식 검증
        |   불허 또는 형식 오류 → 거부
        | 채널 URL 미설정 → mock_sent 반환
        | URL 스킴이 http/https 아님 → 거부
INFRA   | httpx HTTP POST 발송 (follow_redirects=False SSRF 차단, X-Idempotency-Key 첨부, 재시도 0회)
        |   3xx · 비-2xx · 네트워크 오류 → 실패 반환 (FAILED_NO_RETRY)
ROUTER  | sent 반환
```

---

### 3.2 `system`

#### `GET /health` — 생존 확인
- 응답: `200 JSON`

```text
ROUTER  | 즉시 200 반환
```

#### `GET /ready` — 준비 확인
- 응답: `200 JSON`

```text
ROUTER  | 읽기 전용 DB(mcp_readonly) 상태 확인
        |   실패 → 503
        | 200 반환
```

---

## 4. Web BFF (Next.js)

### 4.1 `proxy`

#### `ALL /api/v1/{...path}` — REST API 화이트리스트 프록시
- 진입: `frontend/web/src/app/api/v1/[...path]/route.ts` → `frontend/web/src/lib/bff-proxy.ts`
- 응답: 업스트림 상태 코드 (`204` 빈 본문 보존 · 오류 시 RFC 9457 `502`/`504`)

```text
ROUTER  | 32-hex X-Trace-Id 정규화 · 원시 경로 순회 및 15개 REST 화이트리스트 검증
        |   비허용 경로·메서드 → 400 또는 404 Problem Details
        |   요청 본문 1 MiB 초과 → 413 payload_too_large
INFRA   | 싱글톤 Undici Agent로 ops-api:8000 전달 (redirect: manual · 허용 헤더만 전달)
        |   업스트림 3xx · 연결 오류 → 502 bad_gateway
        |   업스트림 타임아웃 → 504 gateway_timeout
ROUTER  | 허용 응답 헤더만 필터링해 204 null 본문 또는 응답 본문 반환
```

#### `POST /api/v1/chat/stream` · `POST /api/v1/chat/resume` — 무버퍼 SSE 프록시
- 진입: `frontend/web/src/app/api/v1/chat/{stream,resume}/route.ts` (`compress: false`)
- 응답: `200 text/event-stream` (`Cache-Control: no-cache, no-transform`, `X-Accel-Buffering: no`)

```text
ROUTER  | 32-hex X-Trace-Id 정규화 · 요청 본문 1 MiB 상한 검증
INFRA   | 싱글톤 SSE Undici Agent로 ops-api:8000 POST 전달 (request.signal abort 연동)
        |   업스트림 비-2xx 또는 비-SSE → 오류 응답 본문 반환
ROUTER  | pull 기반 ReadableStream으로 청크 즉시 전달
        |   클라이언트 abort 또는 스트림 cancel → 업스트림 abort · reader.cancel 즉시 전파
```

#### `GET /ready` · `GET /docs` · `GET /openapi.json` · `GET /api/web-health` — 상태 · 문서 프록시
- 진입: 명시적 고정 경로 Route Handler (`frontend/web/src/app/{ready,docs,openapi.json,api/web-health}/route.ts`)

```text
ROUTER  | /api/web-health → 즉시 200 JSON 반환
INFRA   | /ready (6초 타임아웃) · /docs · /docs/oauth2-redirect · /openapi.json을 ops-api:8000에 전달
        |   연결 오류 · 타임아웃 → 502 또는 504 Problem Details
ROUTER  | /ready 503 바디 포함 응답 반환
```

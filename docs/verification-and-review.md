# 검증 · 테스트 · 적대적 리뷰 규약 (`docs/verification-and-review.md`)

> 착수 전 변경 브리프, 테스트 계층, 검증 게이트, 고위험 적대적 리뷰 기준입니다.

---

## 1. 착수 전 변경 브리프와 테스트 승격

- **언제 쓰고 언제 빼는가**:
  - **생략**: 오타, 문서·주석·포맷 정리, 외부 동작이 바뀌지 않는 국소 리팩터링.
  - **합의 후 착수**: 동작 추가·변경이나 비자명한 버그 수정 중 요구가 모호하거나 `AGENTS.md` §1 보호 경계(API·SSE·MCP·DB 스키마·진입점·`docs/architecture.md`)·§4 고위험 영역을 건드릴 때. AI가 5~10줄 브리프 초안을 먼저 제시해 합의받은 뒤 착수합니다(`경계 계약 변화` 합의가 §1의 명시적 요청 기준입니다).
  - **요약 후 바로 진행**: 필수 대상이지만 프롬프트나 이슈에 목표·계약·시나리오가 이미 분명하면 착수 시 브리프만 고정하고 바로 진행합니다.
- **포맷 (5~10줄, 머지 후 별도 영구 스펙 문서 없음)**: ① 목표와 제외 범위, ② 경계 계약 변화(`없음` 또는 바뀌는 경계 명시), ③ `Given / When / Then` 1~5개(정상 + 실패·경계 각 1개 이상 권장). 변경 브리프 원문을 [`.github/pull_request_template.md`](../.github/pull_request_template.md)에 그대로 쓰고, 구현이 끝나면 각 시나리오 끝에 `→ tests/...::test_...`만 붙입니다.
- **테스트 승격 기준**: 내부 Mock 호출 횟수(`assert_called`)가 아니라 §2 계층(`unit`/`integration`/`frontend`)의 실제 경계 입출력과 상태 변화를 단언합니다. 머지 뒤 브리프 없이도 의도가 읽히게 행동이 드러나는 테스트명을 쓰고, 이름만으로 경계 조건이 안 드러날 때만 1~2줄 `Given/When/Then` docstring을 남깁니다. 브라우저 E2E가 없는 순수 UI 화면 변경은 PR 2칸에 확인 근거를 적습니다.

---

## 2. 테스트 계층 배치와 작성 원칙

| 디렉터리 | 검증 대상 | 핵심 원칙 |
| :--- | :--- | :--- |
| `backend/.../tests/`, `tests/unit/` | 패키지 단위 로직, 아키텍처 격리·일관성 AST, 계약·인증·보안 가드레일 (`backend/ops/mcp/tests/`는 독립 `.venv` 실행) | 외부 인프라 없이 고속 실행. **`skip`·`skipif`·`xfail` 전면 금지** |
| `tests/integration/` | 실제 DB·캐시·브로커·MCP 서버 기반 권한·락·아웃박스·HITL·SSRF E2E | 실제 인프라 계약 검증. 유료 외부 API·장애 주입만 전용 마커로 분리 |
| `frontend/web/tests/` | 정적 CSP/XSS·계층 경계, BFF 프록시 화이트리스트, SSE/Markdown 파서, 컴포넌트·상태·스탠드얼론 스모크 | Vitest + `smoke-standalone.mjs` (`make test-frontend`, `make smoke-frontend`) |

- **격리와 Fail-Closed**: 공통 테스트 설정은 서비스 격리가 오염되지 않게 앱 모듈을 지연 import합니다. 독립 가상환경 같은 필수 전제가 빠져 있으면 조용히 넘기지 않고 실패시킵니다.
- **헬퍼 분리**: 외부 의존성이 없는 테스트 더블은 단위 영역에, 실제 인프라 제어 헬퍼는 통합 영역에 둡니다.

---

## 3. 필수 검증 게이트

```bash
make lock-check && make check
make test-int  # 런타임·DB·브로커·MCP·통합 경로 영향 시 필수 (로컬 포트 오버라이드 시 환경변수 지정)
```

- `make lock-check && make check`는 루트·MCP 락파일, 린트·포맷, strict Mypy, 단위·격리·계약·`docs/flows.md` 동기화·프론트엔드 테스트를 한 번에 검사합니다.
- 엔드포인트·워커·MCP 도구를 생성·수정·삭제하거나 핵심 분기·락·오류 흐름을 바꿨다면 같은 변경에서 [`docs/flows.md`](flows.md)를 기존 10칸 고정 레일 포맷으로 함께 갱신합니다(`make check`가 서비스별 라우트·MCP 도구 1:1 일치와 레일 정렬을 자동 검증).
- CI는 독립 러너에서 정적·단위 검증과 컨테이너 기반 통합 검증을 자동으로 돌립니다.
- 검색·색인·청킹 로직을 고쳤다면 평가 벤치마크의 상대 우위와 절대 하한선 통과도 확인합니다.

---

## 4. 고위험 변경 적대적 리뷰 (Fresh-Context Review)

아래 영역이 `git diff`에 들어가면 완료 보고 전에 **작성 맥락을 모르는 독립 서브에이전트**로 적대적 리뷰를 돌립니다.

- **대상 영역**: 인증·IDOR·RBAC, 분산 락·트랜잭션·아웃박스 동시성, DB 마이그레이션·Role·VIEW 권한, MCP 쓰기(HITL)·SSRF·보안 미들웨어, 테스트·CI·가드레일 파일 변경.
- **절차**: 독립 서브에이전트에 `git diff`와 [`.github/prompts/adversarial_review.md`](../.github/prompts/adversarial_review.md)를 넘겨 **`CRITICAL` / `HIGH` 0건(`NO_BLOCKING_ISSUES`)**을 확인합니다. *(서브에이전트를 쓸 수 없는 환경에서는 새 세션이나 체크리스트로 직접 점검하고 사유를 남깁니다.)*

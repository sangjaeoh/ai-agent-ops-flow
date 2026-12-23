# 검증 · 테스트 · 적대적 리뷰 규약 (`docs/verification-and-review.md`)

> 변경 코드를 어떤 테스트 계층, 기계적 게이트, 적대적 리뷰 절차로 검증하는지 정의합니다.

---

## 1. 테스트 계층 배치 및 작성 원칙

| 디렉터리 | 검증 역할 | 핵심 원칙 |
| :--- | :--- | :--- |
| `tests/unit/` | 도메인 로직, 아키텍처 격리·일관성 AST, 계약·인증·보안 가드레일 | 외부 인프라 없이 고속 실행. **`skip`·`skipif`·`xfail` 전면 금지** |
| `tests/integration/` | 실제 DB·캐시·브로커·MCP 서버 기반 권한·락·Outbox·HITL·SSRF E2E | 실제 인프라 계약 검증. 외부 유료 API·장애 주입만 전용 마커 분리 |
| `tests/frontend/` | 정적 CSP/XSS 무결성, ES Module 경로, 프론트엔드 파서·유틸 | 번들러 없이 Node 기본 테스트 러너로 고속 실행 |

- **격리 및 Fail-Closed**: 공통 테스트 설정은 서비스 격리 오염을 막기 위해 앱 모듈을 지연 import하며, 독립 가상환경 등 필수 전제 누락 시 조용히 통과시키지 않고 명시적으로 실패시킵니다.
- **헬퍼 분리**: 외부 의존성 없는 테스트 더블은 단위 영역에, 실제 인프라 제어 헬퍼는 통합 영역에 분리 배치합니다.

---

## 2. 필수 결정론적 검증 게이트

```bash
make lock-check && make check
make test-int  # 런타임·DB·브로커·MCP·통합 경로 영향 시 필수 (로컬 포트 오버라이드 시 환경변수 지정)
```

- **`make lock-check && make check`**: 루트·MCP 양쪽 락파일, 린트·포맷, strict Mypy, 단위·격리·계약·프론트엔드 테스트를 일괄 검증합니다.
- **CI 이중 검증**: CI 파이프라인은 독립 클라우드 러너에서 정적·단위 검증과 인프라 컨테이너 기반 통합 검증을 자동 실행합니다.
- **검색 정량 평가**: 검색·색인·청킹 로직을 변경한 경우 평가 벤치마크의 상대 우위 및 절대 하한선 게이트 통과를 확인합니다.

---

## 3. 고위험 변경 적대적 리뷰 (Fresh-Context Review)

아래 고위험 영역이 `git diff`에 포함되면 완료 보고 전 **작성 맥락이 전혀 없는 독립 서브에이전트**로 적대적 리뷰를 수행합니다.

- **대상 영역**: 인증·IDOR·RBAC, 분산 락·트랜잭션·Outbox 동시성, DB 마이그레이션·Role·VIEW 권한, MCP 쓰기(HITL)·SSRF·보안 미들웨어, 테스트·CI·가드레일 파일 변경.
- **절차**: 독립 서브에이전트에 `git diff`와 [`.github/prompts/adversarial_review.md`](../.github/prompts/adversarial_review.md)를 전달해 **`CRITICAL` / `HIGH` 0건(`NO_BLOCKING_ISSUES`)**을 확인합니다. *(서브에이전트 미지원 환경에서는 새 세션 또는 체크리스트 수동 점검 후 사유 기록)*

# `AGENTS.md` — AI 코딩 에이전트 작업 규칙

> AI 코딩 에이전트의 **최상위 불변 경계와 문서 라우팅 맵**입니다.
> 역할별 규칙은 `docs/`에 단방향으로 위임되며, 규칙 간 충돌 시 [`docs/architecture.md`](docs/architecture.md)가 우선합니다.

---

## 1. 절대 불변 경계
- **무단 수정 금지**: 확정된 기존 마이그레이션 리비전, 로컬 시크릿 파일, 아키텍처 정본([`docs/architecture.md`](docs/architecture.md))은 명시적 요청 없이 수정·삭제하지 않습니다.
- **계약 무변경**: 명시적 요청 없이 외부 공개 계약(API·SSE·MCP·DB 스키마·진입점)을 변경하지 않습니다.
- **범위 통제**: 요청 없는 대규모 디렉터리 이동과 임의 `git commit`을 금지합니다.
- **0바이트 `__init__.py`**: 모든 패키지의 `__init__.py`는 0바이트를 유지하고 구체 모듈 경로로 직접 import합니다.

---

## 2. 역할별 규칙 문서 (단방향 라우팅)

| 작업 성격 | 참고 문서 | 핵심 범위 |
| :--- | :--- | :--- |
| 패키지 생성 · 파일 배치 · 새 기능 확장 | [`docs/package-structure.md`](docs/package-structure.md) | 패키지 경계, 프로세스·도메인 격리, 표준 파일명별 코드 책임 |
| 비즈니스 로직 · DB · 예외 · 로깅 · UI 작성 | [`docs/coding-conventions.md`](docs/coding-conventions.md) | 트랜잭션 소유권, Fail-Closed·무재시도, 로깅·타입·CSP |
| 주석 · Docstring 작성 · 코드-문서 동기화 | [`docs/comment-conventions.md`](docs/comment-conventions.md) | 대체 우선 원칙, `Why`·경계 계약, 금지 주석, 부패·충돌 해소 |
| 테스트 작성 · 완료 검증 · 적대적 리뷰 | [`docs/verification-and-review.md`](docs/verification-and-review.md) | 테스트 계층 원칙, 필수 검증 게이트, 고위험 변경 적대적 리뷰 |
| 시스템 구조 · ADR · 보안 위협 모델 | [`docs/architecture.md`](docs/architecture.md) | 서비스 토폴로지, 공식 예외 ADR, DB Role, 장애·확장 기준 |

---

## 3. 완료 전 필수 게이트
완료 보고 전 아래 검증이 모두 종료 코드 `0`인지 확인합니다(세부 기준 및 고위험 변경 적대적 리뷰 절차는 [`docs/verification-and-review.md`](docs/verification-and-review.md)를 따릅니다).

```bash
make lock-check && make check
make test-int  # 런타임·DB·통합 경로 영향 시 필수
```

# `AGENTS.md` — AI 코딩 에이전트 작업 규칙

> AI 코딩 에이전트의 최상위 불변 경계와 문서 안내입니다.
> 역할별 규칙은 `docs/`에 위임하며, 규칙이 충돌하면 [`docs/architecture.md`](docs/architecture.md)를 우선합니다.

---

## 1. 절대 불변 경계
- **무단 수정 금지**: 확정된 마이그레이션 리비전, 로컬 시크릿 파일, 아키텍처 정본 [`docs/architecture.md`](docs/architecture.md)는 명시적 요청 없이 수정하거나 삭제하지 않습니다.
- **계약 무변경**: 명시적 요청 없이 API, SSE, MCP, DB 스키마, 진입점 같은 외부 공개 계약을 바꾸지 않습니다.
- **범위 통제**: 요청 없는 대규모 디렉터리 이동과 임의 `git commit`을 금지합니다.
- **0바이트 `__init__.py`**: 모든 패키지의 `__init__.py`는 0바이트를 유지하고 구체 모듈 경로로 직접 import합니다.

---

## 2. 역할별 규칙 문서

| 작업 성격 | 참고 문서 | 핵심 범위 |
| :--- | :--- | :--- |
| 기존 기능 흐름 파악 · 변경 시 동기화 | [`docs/flows.md`](docs/flows.md) | 라우터 진입, 서비스 분기, DB·큐·외부 연동, 실패 응답 흐름 |
| HTTP API 계약 · 요청/응답 · 오류 규격 | [`docs/api-contract.md`](docs/api-contract.md) | `BaseRequest`/`BaseResponse`, 목록 3종, 커서 토큰, RFC 9457 오류 |
| 패키지 생성 · 파일 배치 · 새 기능 확장 | [`docs/package-structure.md`](docs/package-structure.md) | 패키지 경계, 프로세스·도메인 격리, 표준 파일명별 코드 책임 |
| 비즈니스 로직 · DB · 예외 · 로깅 · UI 작성 | [`docs/coding-conventions.md`](docs/coding-conventions.md) | 트랜잭션 소유권, Fail-Closed·무재시도, 로깅·타입·CSP |
| 주석 · Docstring 작성 · 코드-문서 동기화 | [`docs/comment-conventions.md`](docs/comment-conventions.md) | 대체 우선 원칙, `WHY`·경계 계약, 금지 주석, 부패·충돌 해소 |
| 변경 브리프 · 테스트 · 검증 · 리뷰 | [`docs/verification-and-review.md`](docs/verification-and-review.md) | 착수 전 변경 브리프·테스트 승격, 테스트 계층, 필수 게이트, 적대적 리뷰 |
| 시스템 구조 · ADR · 보안 · 장애 원칙 | [`docs/architecture.md`](docs/architecture.md) | 6서비스 구성, 스키마·3-Role 경계, 핵심 ADR, 보안·장애 격리 |

- **착수 전 변경 브리프**: 동작을 추가·변경하거나 §1 보호 경계·고위험 영역을 건드릴 때, 또는 재현이 비자명한 버그를 고칠 때는 구현 전에 5~10줄 변경 브리프를 합의하고 테스트로 승격합니다. 오타·문서·동작 무변경 리팩터링은 생략하며, 세부 절차는 [`docs/verification-and-review.md`](docs/verification-and-review.md)를 따릅니다.
- **흐름 문서 동기화**: 엔드포인트, 워커, MCP 도구를 추가·수정·삭제하거나 핵심 분기·락·오류 흐름을 바꿀 때는 같은 작업에서 [`docs/flows.md`](docs/flows.md)도 기존 10칸 고정 레일 포맷으로 갱신합니다. 라우트·도구 누락과 레일 정렬은 `make check`가 검사합니다.

---

## 3. 완료 전 필수 게이트

완료 보고 전에 아래 검증이 모두 종료 코드 `0`인지 확인합니다. 세부 기준과 고위험 변경 적대적 리뷰 절차는 [`docs/verification-and-review.md`](docs/verification-and-review.md)를 따릅니다.

```bash
make lock-check && make check
make build-frontend && make smoke-frontend  # 프론트엔드·BFF 변경 시 필수
make test-int  # 런타임·DB·통합 경로 영향 시 필수
```

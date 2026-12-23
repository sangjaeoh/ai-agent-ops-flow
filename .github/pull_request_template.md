<!-- 오타·문서·동작 무변경 리팩터링은 1줄 요약만 남기고 나머지 생략 -->
## 1. 변경 브리프 (착수 전 합의 원문 유지)
- 목표 / 제외 범위:
- 경계 계약 변화 (API·SSE·MCP·DB 스키마·진입점·architecture.md): 없음 / 변경 시 기재

## 2. 검증 시나리오 → 동작 증명
- Given / When / Then → `tests/.../test_x.py::test_y`
- 흐름 문서 동기화: API·워커·MCP·핵심 분기 변경 시 `docs/flows.md` 갱신 완료 (미해당 시 N/A)
- CI 외 확인 (해당 시: UI 화면 캡처 · API/SSE 응답 예시 · 검색 벤치마크 · live_llm):

## 3. 고위험 변경 리뷰 (해당 시만)
- [ ] Fresh-Context 적대적 리뷰 `NO_BLOCKING_ISSUES` 확인 (미해당 시 N/A)

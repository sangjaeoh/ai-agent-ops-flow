from __future__ import annotations

import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from itertools import pairwise
from pathlib import Path

import pytest

from app.knowledge.common.tokenizer import (
    build_tsquery,
    extract_tokens,
    get_kiwi,
    sanitize_tsquery_token,
    tokenize_for_index,
)
from app.knowledge.worker.chunker import chunk_document
from app.shared.contracts.content import (
    compute_content_hash,
    format_board_post_content,
    normalize_content,
)
from app.shared.contracts.events import (
    MAX_EVENT_PAYLOAD_BYTES,
    EventMetadata,
    EventPayload,
    EventPayloadTooLargeError,
    KnowledgeSyncEvent,
    serialize_event_checked,
)

SEED_DIR = Path(__file__).resolve().parents[2] / "data" / "seed"


class TestKoreanTokenizer:
    def test_preserves_clause_numbers_and_doc_codes_alongside_pos_filter(self) -> None:
        text = "사내 규정 POL-EXPENSE 제4조 2항 경비 한도와 EMP-001 연차 규정을 알려줘."
        tokens = extract_tokens(text)

        assert "POL-EXPENSE" in tokens
        assert "제4조" in tokens
        assert "2항" in tokens
        assert "EMP-001" in tokens
        assert "경비" in tokens
        assert "한도" in tokens
        assert "연차" in tokens
        # Korean particles/punctuation should be excluded by POS filter
        assert "을" not in tokens
        assert "과" not in tokens
        assert "." not in tokens

    def test_preserves_branch_clause_numbers_like_je4jo_ui_2(self) -> None:
        text = "POL-EXPENSE 제4조의2 및 제12조의10 예외 기준을 확인해 주세요."
        tokens = extract_tokens(text)
        assert "제4조의2" in tokens
        assert "제12조의10" in tokens

        tsq = build_tsquery(text)
        assert "제4조의2" in tsq
        assert "제12조의10" in tsq

    def test_mixed_case_doc_code_preserved_and_deduplicated(self) -> None:
        tokens = extract_tokens("Pol-Expense 와 pol-expense 및 POL-EXPENSE 확인")
        lowered = [t.lower() for t in tokens]
        assert lowered.count("pol-expense") == 1

    def test_doc_code_regex_does_not_capture_trailing_or_repeated_hyphens(self) -> None:
        tokens = extract_tokens("POL-EXPENSE-- 확인 및 POL-EXPENSE- 안내")
        assert "POL-EXPENSE" in tokens
        assert "POL-EXPENSE--" not in tokens
        assert "POL-EXPENSE-" not in tokens

    def test_tokenize_for_index_produces_space_delimited_tokens(self) -> None:
        indexed = tokenize_for_index("POL-EXPENSE 제4조 2항 회식비 한도")
        assert "POL-EXPENSE" in indexed
        assert "제4조" in indexed
        assert "2항" in indexed
        assert "회식" in indexed or "회식비" in indexed

    def test_build_tsquery_sanitizes_reserved_operators_and_joins_with_or(self) -> None:
        tsq = build_tsquery("연차 & 경비 | (POL-EXPENSE)!:*'\"<> 제4조 2항")
        assert tsq != ""
        # None of the tsquery reserved characters except our ' | ' joiner should remain
        for part in tsq.split(" | "):
            assert part != ""
            assert not re.search(r"[&|!():*'\"\\<>]", part), f"Unsanitized token: {part}"

        parts_lower = {p.lower() for p in tsq.split(" | ")}
        assert "pol-expense" in parts_lower
        assert "제4조" in parts_lower
        assert "2항" in parts_lower
        assert "연차" in parts_lower
        assert "경비" in parts_lower

    @pytest.mark.parametrize("raw", ["", "   ", "!@#$%^&*():|<>'\"", "___---"])
    def test_build_tsquery_empty_token_guard(self, raw: str) -> None:
        assert build_tsquery(raw) == ""

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("POL-EXPENSE", "POL-EXPENSE"),
            ("a&b|c!d(e):*", "abcde"),
            ("---", ""),
            ("___", ""),
            ("제4조!", "제4조"),
        ],
    )
    def test_sanitize_tsquery_token(self, raw: str, expected: str) -> None:
        assert sanitize_tsquery_token(raw) == expected

    def test_get_kiwi_uses_cong_model_and_single_worker(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import app.knowledge.common.tokenizer as tok_mod

        captured_kwargs: dict[str, object] = {}
        warmup_inputs: list[str] = []

        class _FakeKiwi:
            def __init__(self, **kwargs: object) -> None:
                captured_kwargs.update(kwargs)

            def tokenize(self, text: str) -> list[object]:
                warmup_inputs.append(text)
                return []

        monkeypatch.setattr(tok_mod, "_kiwi_instance", None)
        monkeypatch.setattr(tok_mod, "Kiwi", _FakeKiwi)
        instance = get_kiwi()
        assert isinstance(instance, _FakeKiwi)
        assert captured_kwargs == {"model_type": "cong", "num_workers": 1}
        assert warmup_inputs == [""]

    def test_get_kiwi_initializes_and_warms_up_once_under_concurrent_cold_start(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import app.knowledge.common.tokenizer as tok_mod

        count_lock = threading.Lock()
        init_count = 0
        warmup_count = 0

        class _SlowFakeKiwi:
            def __init__(self, **kwargs: object) -> None:
                nonlocal init_count
                del kwargs
                time.sleep(0.02)
                with count_lock:
                    init_count += 1

            def tokenize(self, text: str) -> list[object]:
                nonlocal warmup_count
                assert text == ""
                time.sleep(0.02)
                with count_lock:
                    warmup_count += 1
                return []

        monkeypatch.setattr(tok_mod, "_kiwi_instance", None)
        monkeypatch.setattr(tok_mod, "Kiwi", _SlowFakeKiwi)

        workers = 6
        barrier = threading.Barrier(workers)

        def _call_get_kiwi() -> object:
            barrier.wait(timeout=5.0)
            return get_kiwi()

        with ThreadPoolExecutor(max_workers=workers) as pool:
            instances = list(pool.map(lambda _: _call_get_kiwi(), range(workers)))

        assert init_count == 1
        assert warmup_count == 1
        assert len({id(inst) for inst in instances}) == 1

    def test_get_kiwi_does_not_publish_instance_when_warmup_fails(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import app.knowledge.common.tokenizer as tok_mod

        attempts = 0

        class _FlakyWarmupKiwi:
            def __init__(self, **kwargs: object) -> None:
                nonlocal attempts
                del kwargs
                attempts += 1
                self.attempt = attempts

            def tokenize(self, text: str) -> list[object]:
                assert text == ""
                if self.attempt == 1:
                    raise RuntimeError("warmup failed")
                return []

        monkeypatch.setattr(tok_mod, "_kiwi_instance", None)
        monkeypatch.setattr(tok_mod, "Kiwi", _FlakyWarmupKiwi)

        with pytest.raises(RuntimeError, match="warmup failed"):
            get_kiwi()
        assert tok_mod._kiwi_instance is None

        recovered = get_kiwi()
        assert isinstance(recovered, _FlakyWarmupKiwi)
        assert recovered.attempt == 2
        assert tok_mod._kiwi_instance is recovered


class TestMarkdownClauseChunker:
    def test_chunks_policy_expense_by_clause_and_retains_doc_header(self) -> None:
        policy_md = (SEED_DIR / "policy_expense.md").read_text(encoding="utf-8")
        chunks = chunk_document(policy_md, max_chars=500, overlap=80)

        assert len(chunks) == 5
        assert [c.chunk_index for c in chunks] == [0, 1, 2, 3, 4]
        for chunk in chunks:
            assert len(chunk.content) <= 500
            assert "POL-EXPENSE" in chunk.content
            assert re.fullmatch(r"[0-9a-f]{64}", chunk.content_hash)

        article4 = next(c for c in chunks if "제4조" in c.section_title)
        assert "1인당 월 50,000원 한도" in article4.content
        assert "2항:" in article4.content

    def test_splits_plain_clause_headings_without_markdown_hashes(self) -> None:
        text = (
            "제1조 (총칙)\n"
            "본 문서는 테스트 규정입니다.\n"
            "제2조 (한도)\n"
            "월 한도는 50,000원입니다.\n"
            "제2조의2 (특별 예외)\n"
            "예외 기간에는 별도 한도를 적용합니다."
        )
        chunks = chunk_document(text, max_chars=500, overlap=80)
        assert len(chunks) == 3
        assert chunks[0].section_title == "제1조 (총칙)"
        assert chunks[1].section_title == "제2조 (한도)"
        assert chunks[2].section_title == "제2조의2 (특별 예외)"

    def test_high_overlap_ratio_does_not_degenerate_into_one_char_sliding(self) -> None:
        # Regression: when overlap > (max_chars - overlap) / 2 and an early newline exists,
        # boundary search must stay past `start + overlap` instead of advancing by 1 char/chunk.
        text = "라인1\n" + ("가" * 50) + "\n" + ("나" * 300)
        chunks = chunk_document(text, max_chars=100, overlap=80)
        assert len(chunks) <= 20
        assert all(0 < len(c.content) <= 100 for c in chunks)
        assert "라인1" in chunks[0].content
        assert chunks[-1].content.endswith("나" * 10)

    def test_long_section_respects_500_char_bound_and_80_char_overlap(self) -> None:
        sentences = [f"문장번호{i:03d}: 경비 정산 증빙 서류와 법인카드 전표 제출 절차 안내입니다." for i in range(40)]
        long_text = "## 제9조 (장문 규정)\n" + " ".join(sentences)
        assert len(long_text) > 1200

        chunks = chunk_document(long_text, max_chars=500, overlap=80)
        assert len(chunks) >= 3
        for idx, chunk in enumerate(chunks):
            assert chunk.chunk_index == idx
            assert chunk.section_title == "제9조 (장문 규정)"
            assert 0 < len(chunk.content) <= 500

        # Consecutive chunks should share overlapping content from the tail of the prior chunk
        for prev, curr in pairwise(chunks):
            tail_probe = prev.content[-40:].strip()
            # At least part of the trailing words from prev must appear near the start of curr
            tail_words = [w for w in tail_probe.split() if len(w) >= 3]
            assert any(word in curr.content[:140] for word in tail_words)

    def test_unbroken_long_token_does_not_hang_and_bounds_length(self) -> None:
        unbroken = "가" * 1250
        chunks = chunk_document(unbroken, max_chars=500, overlap=80)
        assert len(chunks) >= 3
        assert all(len(c.content) <= 500 for c in chunks)
        # Verify exact overlap when no separator exists
        assert chunks[0].content[-80:] == chunks[1].content[:80]

    def test_content_hash_normalization_is_canonical(self) -> None:
        raw_a = "  # 제목  \r\n본문 첫줄   \r\n둘째줄\r\n  "
        raw_b = "# 제목\n본문 첫줄\n둘째줄"
        assert normalize_content(raw_a) == raw_b
        assert compute_content_hash(raw_a) == compute_content_hash(raw_b)
        assert re.fullmatch(r"[0-9a-f]{64}", compute_content_hash(raw_b))

    def test_utf8_200kib_event_envelope_validation_with_multibyte_korean_text(self) -> None:
        base_event = KnowledgeSyncEvent(
            source_type="POLICY_DOC",
            source_key="POL-LARGE",
            source_version=1,
            op_type="UPSERT",
            op_rank=0,
            content_hash=compute_content_hash("placeholder"),
            trace_id="0" * 32,
            payload=EventPayload(
                title="대용량 규정",
                body="",
                metadata=EventMetadata(doc_code="POL-LARGE", effective_date="2026-12-16"),
            ),
        )
        overhead = len(serialize_event_checked(base_event))
        remaining = MAX_EVENT_PAYLOAD_BYTES - overhead
        # Each Korean character is 3 UTF-8 bytes; pad remainder with ASCII bytes for exact 204,800 B.
        korean_count = remaining // 3
        ascii_pad = remaining % 3
        exact_body = ("가" * korean_count) + ("x" * ascii_pad)
        assert len(exact_body) < MAX_EVENT_PAYLOAD_BYTES  # Far fewer chars than bytes!

        exact_event = base_event.model_copy(
            update={
                "content_hash": compute_content_hash(exact_body),
                "payload": EventPayload(
                    title="대용량 규정",
                    body=exact_body,
                    metadata=EventMetadata(doc_code="POL-LARGE", effective_date="2026-12-16"),
                ),
            }
        )
        encoded = serialize_event_checked(exact_event)
        assert len(encoded) == MAX_EVENT_PAYLOAD_BYTES

        over_body = exact_body + "가"  # +3 UTF-8 bytes -> 204,803 bytes (> 200 KiB)
        over_event = base_event.model_copy(
            update={
                "content_hash": compute_content_hash(over_body),
                "payload": EventPayload(
                    title="대용량 규정",
                    body=over_body,
                    metadata=EventMetadata(doc_code="POL-LARGE", effective_date="2026-12-16"),
                ),
            }
        )
        with pytest.raises(EventPayloadTooLargeError) as exc_info:
            serialize_event_checked(over_event)
        assert exc_info.value.actual_bytes == MAX_EVENT_PAYLOAD_BYTES + 3

    def test_board_post_formatting_and_empty_or_invalid_inputs(self) -> None:
        formatted = format_board_post_content(
            title="12월 연말 회식비 예외 안내",
            department="총무팀",
            category="NOTICE",
            content="한시적으로 80,000원 지원",
        )
        assert formatted == "12월 연말 회식비 예외 안내\n[총무팀/NOTICE]\n한시적으로 80,000원 지원"

        assert chunk_document("") == []
        assert chunk_document("   \n\t  ") == []

        with pytest.raises(ValueError, match="max_chars"):
            chunk_document("hello", max_chars=0)
        with pytest.raises(ValueError, match="overlap"):
            chunk_document("hello", max_chars=100, overlap=100)
        with pytest.raises(ValueError, match="overlap"):
            chunk_document("hello", max_chars=100, overlap=-1)

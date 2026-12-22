from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urlparse, urlunparse

from langchain_core.messages import HumanMessage, SystemMessage, ToolMessage
from langchain_core.tools import tool
from pydantic_settings import BaseSettings, SettingsConfigDict

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from app.ops.agent.graph import RouteDecision, extract_streamable_text, make_approval_id
from app.ops.config import OpsSettings, get_ops_settings
from app.ops.llm import LITELLM_MODEL_METADATA_KEY, LLMConfigurationError, ModelRouter
from app.ops.observability import ObservabilityManager, normalize_model_name

FALLBACK_TEST_ALIAS = "ops-fast-fallback-test"
MAIN_FALLBACK_ALIAS = "ops-main-fallback"


@tool
def lookup_expense_policy(doc_code: str) -> str:
    """문서 코드(예: POL-EXPENSE)로 사내 경비 규정 요약을 조회한다."""
    return f"[{doc_code}] 팀 회식비는 1인당 월 50,000원 한도 내에서 실비 지원합니다."


def _extract_reasoning_payloads(chunk: Any) -> list[str]:
    found: list[str] = []
    additional_kwargs = getattr(chunk, "additional_kwargs", None)
    if isinstance(additional_kwargs, dict):
        for key in ("reasoning_content", "redacted_thinking", "thinking", "reasoning"):
            val = additional_kwargs.get(key)
            if isinstance(val, str) and val.strip():
                found.append(val.strip())

    content = getattr(chunk, "content", None)
    if isinstance(content, list):
        for block in content:
            if not isinstance(block, dict):
                continue
            block_type = str(block.get("type", "")).lower()
            if block_type in ("thinking", "reasoning", "reasoning_content", "redacted_thinking", "thought"):
                for field in ("text", "thinking", "reasoning", "reasoning_content"):
                    val = block.get(field)
                    if isinstance(val, str) and val.strip():
                        found.append(val.strip())
            else:
                for key in ("reasoning_content", "redacted_thinking", "thinking", "reasoning"):
                    val = block.get(key)
                    if isinstance(val, str) and val.strip():
                        found.append(val.strip())
    return found


def _collect_stream_metadata(
    chunks: list[Any],
    *,
    callback: Any | None = None,
) -> tuple[str, str | None, str | None, dict[str, Any] | None]:
    text_parts: list[str] = []
    header_model: str | None = None
    body_model: str | None = None
    usage_metadata: dict[str, Any] | None = None

    for chunk in chunks:
        streamed = extract_streamable_text(chunk)
        for hidden in _extract_reasoning_payloads(chunk):
            if hidden and hidden in streamed:
                raise RuntimeError(f"Reasoning/thinking payload leaked into user-facing text: {hidden[:60]!r}")
        if streamed:
            text_parts.append(streamed)

        meta = getattr(chunk, "response_metadata", None)
        if isinstance(meta, dict):
            header_candidate = meta.get(LITELLM_MODEL_METADATA_KEY)
            if isinstance(header_candidate, str) and header_candidate.strip():
                header_model = header_candidate.strip()
            candidate = meta.get("model_name") or meta.get("model")
            if isinstance(candidate, str) and candidate.strip():
                body_model = candidate.strip()

        usage = getattr(chunk, "usage_metadata", None)
        if isinstance(usage, dict) and (usage.get("input_tokens", 0) > 0 or usage.get("output_tokens", 0) > 0):
            usage_metadata = usage

    cb_raw_model = getattr(callback, "last_raw_model", None) if callback is not None else None
    resolved_raw = (
        header_model
        if header_model
        else (cb_raw_model.strip() if isinstance(cb_raw_model, str) and cb_raw_model.strip() else body_model)
    )
    return "".join(text_parts), resolved_raw, body_model, usage_metadata


async def run_smoke(*, base_url_override: str | None = None) -> int:
    settings: OpsSettings = get_ops_settings()
    if base_url_override:
        settings = settings.model_copy(update={"litellm_llm_base_url": base_url_override})

    if not settings.litellm_llm_base_url.strip() or not settings.litellm_master_key.strip():
        print(
            "ERROR: LITELLM_LLM_BASE_URL and LITELLM_MASTER_KEY must be configured.",
            file=sys.stderr,
        )
        return 1

    obs = ObservabilityManager(settings)
    router = ModelRouter(settings)
    trace_id = obs.create_trace_id()

    print(
        f"[smoke_litellm] base_url={settings.litellm_llm_base_url}, "
        f"fast={settings.llm_fast_alias}, main={settings.llm_main_alias}, "
        f"main_fallback={MAIN_FALLBACK_ALIAS}, fallback_test={FALLBACK_TEST_ALIAS}, "
        f"langfuse={'enabled' if obs.enabled else 'noop'}, trace_id={trace_id}"
    )

    try:
        with obs.trace_span(
            trace_id=trace_id,
            name="smoke_litellm",
            user_id=settings.default_user_id or "smoke-user",
            session_id="smoke-litellm-session",
            metadata={"script": "smoke_litellm.py"},
        ):
            cb = obs.create_callback_handler()
            callbacks = [cb] if cb is not None else []
            config: dict[str, Any] = {"callbacks": callbacks} if callbacks else {}

            # 1. ops-fast: RouteDecision 구조화 출력, reasoning_effort 호환, 실제 모델명 귀속 검증
            fast_model = router.get_fast_model()
            structured = fast_model.with_structured_output(RouteDecision)
            decision = await structured.ainvoke(
                [
                    SystemMessage(content="의도를 'simple' 또는 'ops_query' 중 하나로 분류하세요."),
                    HumanMessage(content="안녕하세요, 무엇을 도와줄 수 있나요?"),
                ],
                config=config,
            )
            if not isinstance(decision, RouteDecision):
                raise TypeError(f"Expected RouteDecision, got {type(decision).__name__}")
            if decision.route not in ("simple", "ops_query"):
                raise ValueError(f"Unexpected route value: {decision.route!r}")
            if cb is not None and (not cb.last_resolved_model or cb.last_resolved_model == settings.llm_fast_alias):
                raise RuntimeError(
                    f"Expected resolved raw model name in Langfuse callback on ops-fast structured output, "
                    f"got raw={cb.last_raw_model!r} resolved={cb.last_resolved_model!r}"
                )
            print(
                f"[PASS] 1/5 ops-fast structured output -> route={decision.route}"
                + (f", resolved={cb.last_resolved_model}" if cb is not None else "")
            )

            # 2. ops-fast: 스트리밍, 실제 모델명 귀속, 추론 토큰 미노출, Langfuse 콜백 일치 검증
            fast_chunks = [
                chunk
                async for chunk in fast_model.astream(
                    [HumanMessage(content="사내 워크스페이스 Ops 허브 스모크 테스트입니다. 한 문장으로 답해 주세요.")],
                    config=config,
                )
            ]
            fast_text, fast_raw_model, fast_body_model, fast_usage = _collect_stream_metadata(
                fast_chunks,
                callback=cb,
            )
            if not fast_text.strip():
                raise RuntimeError("Expected non-empty streamed text from ops-fast")
            if not fast_raw_model or fast_raw_model == settings.llm_fast_alias:
                raise RuntimeError(
                    f"Expected resolved raw model name (header or body), got raw={fast_raw_model!r} body={fast_body_model!r}"
                )
            fast_normalized = normalize_model_name(fast_raw_model)
            if cb is not None and cb.last_resolved_model != fast_normalized:
                raise RuntimeError(
                    f"Langfuse callback model mismatch: callback={cb.last_resolved_model!r} "
                    f"vs expected={fast_normalized!r}"
                )
            print(
                f"[PASS] 2/5 ops-fast stream -> raw_model={fast_raw_model}, "
                f"body_model={fast_body_model}, normalized={fast_normalized}, usage={fast_usage}"
            )

            # 3. ops-main: reasoning_effort 호환 및 thought_signature를 보존하는 2턴 도구 호출 검증
            main_model = router.get_main_model()
            main_turn1_model = main_model.bind_tools([lookup_expense_policy], tool_choice="required")
            turn1_messages = [
                SystemMessage(
                    content=(
                        "사내 규정 조회 요청에는 반드시 lookup_expense_policy 도구를 호출해 "
                        "근거를 확인한 뒤 답변하세요."
                    )
                ),
                HumanMessage(content="POL-EXPENSE 규정의 회식비 한도를 조회해서 한 문장으로 알려 주세요."),
            ]
            ai_turn1 = await main_turn1_model.ainvoke(turn1_messages, config=config)
            turn1_meta = getattr(ai_turn1, "response_metadata", None)
            turn1_raw = (
                turn1_meta.get(LITELLM_MODEL_METADATA_KEY)
                or turn1_meta.get("model_name")
                or turn1_meta.get("model")
                if isinstance(turn1_meta, dict)
                else None
            )
            if not isinstance(turn1_raw, str) or not turn1_raw.strip() or turn1_raw.strip() == settings.llm_main_alias:
                raise RuntimeError(
                    f"Expected resolved raw model name on ops-main turn 1, got raw={turn1_raw!r} meta={turn1_meta!r}"
                )
            turn1_normalized = normalize_model_name(turn1_raw)
            if cb is not None and cb.last_resolved_model != turn1_normalized:
                raise RuntimeError(
                    f"Langfuse callback model mismatch on ops-main turn 1: callback={cb.last_resolved_model!r} "
                    f"vs expected={turn1_normalized!r}"
                )
            tool_calls = getattr(ai_turn1, "tool_calls", None) or []
            if not tool_calls:
                raise RuntimeError("Expected ops-main turn 1 to emit at least one tool_call")

            first_call = tool_calls[0]
            tool_call_id = str(first_call.get("id", ""))
            if not tool_call_id:
                raise RuntimeError(f"Expected non-empty tool_call id, got {first_call!r}")
            approval_id = make_approval_id("smoke-thread", tool_call_id)
            tool_args = first_call.get("args") or {"doc_code": "POL-EXPENSE"}
            tool_output = lookup_expense_policy.invoke(tool_args)

            main_turn2_model = main_model.bind_tools([lookup_expense_policy])
            turn2_chunks = [
                chunk
                async for chunk in main_turn2_model.astream(
                    [
                        *turn1_messages,
                        ai_turn1,
                        ToolMessage(content=str(tool_output), tool_call_id=tool_call_id),
                    ],
                    config=config,
                )
            ]
            main_text, main_raw_model, main_body_model, main_usage = _collect_stream_metadata(
                turn2_chunks,
                callback=cb,
            )
            if not main_text.strip():
                raise RuntimeError("Expected non-empty final answer from ops-main turn 2")
            if not main_raw_model or main_raw_model == settings.llm_main_alias:
                raise RuntimeError(
                    f"Expected resolved raw model name on ops-main turn 2, got raw={main_raw_model!r} body={main_body_model!r}"
                )
            if not main_usage or main_usage.get("input_tokens", 0) <= 0 or main_usage.get("output_tokens", 0) <= 0:
                raise RuntimeError(f"Invalid usage_metadata on ops-main turn 2: {main_usage!r}")
            main_normalized = normalize_model_name(main_raw_model)
            if cb is not None and cb.last_resolved_model != main_normalized:
                raise RuntimeError(
                    f"Langfuse callback model mismatch on ops-main: callback={cb.last_resolved_model!r} "
                    f"vs expected={main_normalized!r}"
                )
            print(
                f"[PASS] 3/5 ops-main 2-turn tool call (thought_signature OK) -> "
                f"raw_model={main_raw_model}, body_model={main_body_model}, "
                f"approval_id={approval_id}, usage={main_usage}"
            )

            # 4. ops-main -> ops-main-fallback: thought_signature를 유지한 동일 벤더군 2턴 인계 검증
            main_fallback_turn2_model = router.get_model(MAIN_FALLBACK_ALIAS).bind_tools([lookup_expense_policy])
            main_fb_chunks = [
                chunk
                async for chunk in main_fallback_turn2_model.astream(
                    [
                        *turn1_messages,
                        ai_turn1,
                        ToolMessage(content=str(tool_output), tool_call_id=tool_call_id),
                    ],
                    config=config,
                )
            ]
            main_fb_text, main_fb_raw_model, main_fb_body_model, main_fb_usage = _collect_stream_metadata(
                main_fb_chunks,
                callback=cb,
            )
            if not main_fb_text.strip():
                raise RuntimeError("Expected non-empty final answer from ops-main-fallback turn 2")
            if not main_fb_raw_model or main_fb_raw_model in (MAIN_FALLBACK_ALIAS, settings.llm_main_alias):
                raise RuntimeError(
                    f"Expected resolved raw model name on ops-main-fallback turn 2, "
                    f"got raw={main_fb_raw_model!r} body={main_fb_body_model!r}"
                )
            if not main_fb_usage or main_fb_usage.get("input_tokens", 0) <= 0 or main_fb_usage.get("output_tokens", 0) <= 0:
                raise RuntimeError(f"Invalid usage_metadata on ops-main-fallback turn 2: {main_fb_usage!r}")
            main_fb_normalized = normalize_model_name(main_fb_raw_model)
            if cb is not None and cb.last_resolved_model != main_fb_normalized:
                raise RuntimeError(
                    f"Langfuse callback model mismatch on ops-main-fallback: callback={cb.last_resolved_model!r} "
                    f"vs expected={main_fb_normalized!r}"
                )
            print(
                f"[PASS] 4/5 ops-main -> {MAIN_FALLBACK_ALIAS} 2-turn handoff (thought_signature OK) -> "
                f"raw_model={main_fb_raw_model}, body_model={main_fb_body_model}, "
                f"normalized={main_fb_normalized}, usage={main_fb_usage}"
            )

            # 5. ops-fast-fallback-test: 결정적 Pre-Stream 폴백과 실제 모델명 귀속 검증
            fallback_model = router.get_model(FALLBACK_TEST_ALIAS)
            fb_chunks = [
                chunk
                async for chunk in fallback_model.astream(
                    [HumanMessage(content="폴백 스모크 테스트입니다. 'OK'라고 짧게 답해 주세요.")],
                    config=config,
                )
            ]
            fb_text, fb_raw_model, fb_body_model, fb_usage = _collect_stream_metadata(
                fb_chunks,
                callback=cb,
            )
            if not fb_text.strip():
                raise RuntimeError("Expected non-empty streamed text from ops-fast-fallback-test")
            if (
                not fb_raw_model
                or fb_raw_model in (FALLBACK_TEST_ALIAS, settings.llm_fast_alias, settings.llm_main_alias)
                or "invalid-model-for-fallback-smoke" in fb_raw_model
            ):
                raise RuntimeError(
                    f"Expected resolved fallback model name, got raw={fb_raw_model!r} body={fb_body_model!r}"
                )
            fb_normalized = normalize_model_name(fb_raw_model)
            if cb is not None and cb.last_resolved_model != fb_normalized:
                raise RuntimeError(
                    f"Langfuse callback model mismatch on fallback: callback={cb.last_resolved_model!r} "
                    f"vs expected={fb_normalized!r}"
                )
            print(
                f"[PASS] 5/5 {FALLBACK_TEST_ALIAS} deterministic fallback -> "
                f"raw_model={fb_raw_model}, body_model={fb_body_model}, "
                f"normalized={fb_normalized}, usage={fb_usage}"
            )
    except LLMConfigurationError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    finally:
        await router.aclose()
        obs.flush()

    if obs.enabled:
        print(f"[PASS] Langfuse v5 OTel trace flushed -> trace_id={trace_id}")
    else:
        print("[PASS] Langfuse No-Op fail-open verified (credentials not configured)")
    return 0


class _SmokeHostSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    litellm_host_port: int | None = None


def _resolve_cli_base_url(cli_override: str | None) -> str | None:
    if cli_override and cli_override.strip():
        return cli_override.strip()
    if os.environ.get("LITELLM_LLM_BASE_URL", "").strip():
        return None
    host_port = os.environ.get("LITELLM_HOST_PORT", "").strip()
    if host_port:
        return f"http://localhost:{host_port}/v1"
    dotenv_port = _SmokeHostSettings().litellm_host_port
    if not Path("/.dockerenv").exists():
        if dotenv_port is not None:
            return f"http://localhost:{dotenv_port}/v1"
        parsed = urlparse(get_ops_settings().litellm_llm_base_url)
        if parsed.hostname == "litellm":
            port_part = f":{parsed.port}" if parsed.port else ""
            return urlunparse(parsed._replace(netloc=f"localhost{port_part}"))
    return None


def main() -> None:
    parser = argparse.ArgumentParser(description="Verify LiteLLM Proxy + ChatOpenAI + Langfuse v5 integration boundary.")
    parser.add_argument(
        "--base-url",
        default=None,
        help="Override LITELLM_LLM_BASE_URL (e.g., http://localhost:4000/v1).",
    )
    args = parser.parse_args()
    raise SystemExit(asyncio.run(run_smoke(base_url_override=_resolve_cli_base_url(args.base_url))))


if __name__ == "__main__":
    main()

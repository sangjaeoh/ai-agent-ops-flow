from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncIterator
from contextlib import suppress
from typing import Any

import anyio
from fastapi.responses import StreamingResponse
from langchain_core.messages import HumanMessage
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.ops.agent.graph import (
    NODE_TIER_MAP,
    AgentContext,
    should_stream_chunk,
)
from app.ops.agent.memory import schedule_background_profile_extraction
from app.ops.agent.prompts import PROMPT_VERSIONS
from app.ops.chat.guards import (
    extract_final_ai_text,
    extract_interrupt_payload,
)
from app.ops.chat.sse_protocol import (
    LockReleasingStreamingResponse,
    SseRuntimeConfig,
    build_stream_error_frame,
    format_sse,
    is_stream_interruption_error,
)
from app.ops.domain.repository import insert_chat_audit_log
from app.ops.domain.schemas import (
    DoneEventPayload,
    ErrorEventPayload,
    SourceItemPayload,
    SourcesEventPayload,
    StatusEventPayload,
    TokenEventPayload,
)
from app.ops.errors import DB_POOL_TIMEOUT_ERRORS
from app.ops.locks import (
    LockLease,
    run_lock_heartbeat,
)
from app.ops.metrics import MetricsRegistry
from app.ops.runtime import OpsRuntime
from app.shared.logging import thread_id_var, trace_id_var
from app.shared.version import APP_VERSION_SHORT

logger = logging.getLogger(__name__)

__all__ = [
    "GraphStreamTranslator",
    "GuardedSseStreamRunner",
    "LockReleasingStreamingResponse",
    "SseRuntimeConfig",
    "create_sse_stream_response",
    "format_sse",
    "is_stream_interruption_error",
]


def _validate_source_items(raw_sources: list[Any], *, thread_id: str) -> list[SourceItemPayload]:
    """상태 델타에 담긴 출처 목록을 검증하고 잘못된 항목은 건너뛴다."""
    validated: list[SourceItemPayload] = []
    for src in raw_sources:
        if not isinstance(src, dict) or not src.get("source_id"):
            continue
        try:
            validated.append(
                SourceItemPayload(
                    source_id=str(src["source_id"]),
                    source_type=str(src["source_type"]),
                    title=str(src["title"]),
                    score=float(src["score"]),
                )
            )
        except (KeyError, TypeError, ValueError, ValidationError) as item_exc:
            logger.warning(
                "유효하지 않은 SourceItemPayload 건너뜀 (thread_id=%s): %s",
                thread_id,
                item_exc,
                extra={"event": "sse_invalid_source_item"},
            )
    return validated


async def _cancel_task(task: asyncio.Task[Any] | None) -> None:
    if task is None or task.done():
        return
    task.cancel()
    with suppress(asyncio.CancelledError, Exception):
        await task


async def _persist_assistant_audit_log(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    thread_id: str,
    turn_id: str,
    user_id: str,
    content: str,
    route: str,
    trace_id: str,
    sources_json: list[dict[str, Any]],
    latency_ms: int,
    has_emitted_tokens: bool,
    metrics: MetricsRegistry | None,
) -> str | None:
    """어시스턴트 응답 감사 로그를 저장하고 실패 시 SSE error 프레임을 반환한다."""
    try:
        async with session_factory() as session:
            await insert_chat_audit_log(
                session,
                thread_id=thread_id,
                turn_id=turn_id,
                user_id=user_id,
                role="assistant",
                content=content,
                route=route,
                trace_id=trace_id,
                sources_json=sources_json,
                latency_ms=latency_ms,
            )
        return None
    except Exception as exc:
        if isinstance(exc, DB_POOL_TIMEOUT_ERRORS) and metrics is not None:
            metrics.db_pool_exhausted_total.inc()
        logger.error(
            "어시스턴트 감사 로그 저장 실패 (thread_id=%s, turn_id=%s)",
            thread_id,
            turn_id,
            exc_info=(type(exc), exc, exc.__traceback__),
        )
        return format_sse(
            "error",
            ErrorEventPayload(
                code="stream_error",
                message="Failed to persist chat audit log.",
                retryable=False,
                partial=has_emitted_tokens,
            ).model_dump(),
        )


class GraphStreamTranslator:
    """LangGraph `messages`/`updates` 이벤트를 SSE 프레임과 최종 턴 상태로 변환한다."""

    def __init__(
        self,
        *,
        thread_id: str,
        initial_route: str,
        initial_iterations: int,
        initial_sources: list[dict[str, Any]],
        ttft_route_path: str,
        metrics: MetricsRegistry | None,
    ) -> None:
        self._thread_id = thread_id
        self._ttft_route_path = ttft_route_path
        self._metrics = metrics

        self.route: str = initial_route
        self.iterations: int = initial_iterations
        self.latest_sources: list[dict[str, Any]] = [dict(item) for item in initial_sources if isinstance(item, dict)]
        self.stop_reason: str = "completed"
        self.interrupted: bool = False
        self.last_status_node: str | None = None
        self.last_emitted_source_ids: tuple[str, ...] = ()
        self.has_emitted_tokens: bool = False
        self.streamed_tokens: list[str] = []
        self.final_assistant_text: str | None = None

    @property
    def assistant_content(self) -> str:
        if self.has_emitted_tokens:
            return "".join(self.streamed_tokens)
        return self.final_assistant_text or ""

    def maybe_status_frame(self, node_name: str | None) -> str | None:
        if not node_name or node_name == self.last_status_node:
            return None
        self.last_status_node = node_name
        return format_sse(
            "status",
            StatusEventPayload(
                thread_id=self._thread_id,
                node=node_name,
                tier=NODE_TIER_MAP.get(node_name),
            ).model_dump(),
        )

    def translate_messages_part(self, part_data: Any, *, start_ts: float) -> list[str]:
        frames: list[str] = []
        message_chunk, metadata = part_data
        node_name = metadata.get("langgraph_node") if isinstance(metadata, dict) else None

        status_frame = self.maybe_status_frame(node_name)
        if status_frame is not None:
            frames.append(status_frame)

        token_text = should_stream_chunk(node_name, message_chunk)
        if token_text:
            if not self.has_emitted_tokens:
                self.has_emitted_tokens = True
                if self._metrics is not None:
                    self._metrics.sse_ttft_seconds.labels(path=self._ttft_route_path).observe(
                        max(0.0, time.perf_counter() - start_ts)
                    )
            self.streamed_tokens.append(token_text)
            frames.append(format_sse("token", TokenEventPayload(content=token_text).model_dump()))
        return frames

    def translate_updates_part(self, update_map: Any) -> list[str]:
        if not isinstance(update_map, dict):
            return []

        frames: list[str] = []
        for node_name, state_delta in update_map.items():
            if node_name == "__interrupt__":
                approval_payload = extract_interrupt_payload(state_delta, self._thread_id)
                if approval_payload is not None:
                    self.interrupted = True
                    frames.append(format_sse("approval_required", approval_payload.model_dump()))
                continue

            status_frame = self.maybe_status_frame(node_name)
            if status_frame is not None:
                frames.append(status_frame)

            if not isinstance(state_delta, dict):
                continue

            if state_delta.get("route"):
                self.route = str(state_delta["route"])
            if state_delta.get("stop_reason"):
                self.stop_reason = str(state_delta["stop_reason"])
            if state_delta.get("iteration_count") is not None:
                self.iterations = int(state_delta["iteration_count"])

            extracted_final = extract_final_ai_text(node_name, state_delta)
            if extracted_final is not None:
                self.final_assistant_text = extracted_final

            raw_sources = state_delta.get("sources")
            if isinstance(raw_sources, list) and raw_sources:
                validated_items = _validate_source_items(raw_sources, thread_id=self._thread_id)
                if validated_items:
                    source_ids = tuple(item.source_id for item in validated_items)
                    self.latest_sources = [item.model_dump() for item in validated_items]
                    if source_ids != self.last_emitted_source_ids:
                        self.last_emitted_source_ids = source_ids
                        frames.append(format_sse("sources", SourcesEventPayload(items=validated_items).model_dump()))
        return frames

    def translate_part(self, item: dict[str, Any], *, start_ts: float) -> list[str]:
        part_type = item.get("type")
        if part_type == "messages":
            return self.translate_messages_part(item["data"], start_ts=start_ts)
        if part_type == "updates":
            return self.translate_updates_part(item["data"])
        return []


def compute_recursion_limit(max_iterations: int) -> int:
    """`max_iterations` 설정에 맞춰 LangGraph `recursion_limit` 하한(25)을 동적으로 계산한다."""
    return max(25, max_iterations * 4 + 10)


class GuardedSseStreamRunner:
    """분산 락 하트비트, 드레인 취소, keepalive, Langfuse 스팬을 조율하는 SSE 스트림 실행기."""

    def __init__(
        self,
        *,
        runtime: OpsRuntime,
        thread_id: str,
        user_id: str,
        lease: LockLease,
        graph_input: Any,
        span_name: str,
        turn_id: str,
        trace_id: str,
        ops_session_factory: async_sessionmaker[AsyncSession] | None = None,
        initial_route: str = "ops_query",
        initial_iterations: int = 0,
        initial_sources: list[dict[str, Any]] | None = None,
        user_messages: list[HumanMessage] | None = None,
    ) -> None:
        self._runtime = runtime
        self._thread_lock = runtime.require_thread_lock()
        self._graph = runtime.require_graph()
        self._obs = runtime.require_observability()
        self._metrics = runtime.metrics
        self._session_factory = ops_session_factory if ops_session_factory is not None else runtime.ops_session_factory
        self._config = SseRuntimeConfig.from_settings(runtime.settings)

        self._thread_id = thread_id
        self._user_id = user_id
        self._lease = lease
        self._graph_input = graph_input
        self._span_name = span_name
        self._turn_id = turn_id
        self._trace_id = trace_id
        self._initial_route = initial_route
        self._initial_iterations = initial_iterations
        self._initial_sources = list(initial_sources or [])
        self._user_messages = list(user_messages or [])
        self._ttft_route_path = "/api/v1/chat/resume" if span_name == "chat_resume" else "/api/v1/chat/stream"

    async def _produce_graph_stream(self, part_queue: asyncio.Queue[tuple[str, Any]]) -> None:
        """전용 프로듀서 태스크 내부에 OTel `trace_span` 컨텍스트를 고정해 그래프 이벤트를 큐에 적재한다."""
        try:
            with self._obs.trace_span(
                trace_id=self._trace_id,
                name=self._span_name,
                user_id=self._user_id,
                session_id=self._thread_id,
                metadata={"version": APP_VERSION_SHORT, "prompt_versions": PROMPT_VERSIONS},
            ):
                cb = self._obs.create_callback_handler()
                run_config: dict[str, Any] = {
                    "configurable": {"thread_id": self._thread_id},
                    "recursion_limit": compute_recursion_limit(self._config.max_iterations),
                    "metadata": {
                        "user_id": self._user_id,
                        "thread_id": self._thread_id,
                        "trace_id": self._trace_id,
                        "prompt_versions": PROMPT_VERSIONS,
                    },
                }
                if cb is not None:
                    run_config["callbacks"] = [cb]

                context = AgentContext(
                    user_id=self._user_id,
                    thread_id=self._thread_id,
                    turn_id=self._turn_id,
                    trace_id=self._trace_id,
                    compression_enabled=self._config.compression_enabled,
                    max_iterations=self._config.max_iterations,
                    prune_trigger_messages=self._config.prune_trigger_messages,
                    prune_keep_messages=self._config.prune_keep_messages,
                    simple_prune_threshold=self._config.simple_prune_threshold,
                    max_summary_tokens=self._config.max_summary_tokens,
                )
                async for part in self._graph.astream(
                    self._graph_input,
                    config=run_config,
                    context=context,
                    stream_mode=["messages", "updates"],
                    version="v2",
                ):
                    await part_queue.put(("part", part))
            await part_queue.put(("eof", None))
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            await part_queue.put(("error", exc))

    async def _check_abort_frame(
        self,
        *,
        lock_lost_event: asyncio.Event,
        stream_task: asyncio.Task[None] | None,
        has_emitted_tokens: bool,
    ) -> str | None:
        if lock_lost_event.is_set():
            await _cancel_task(stream_task)
            self._metrics.lock_lost_total.inc()
            return format_sse(
                "error",
                ErrorEventPayload(
                    code="lock_lost",
                    message="Distributed thread lock ownership was lost.",
                    retryable=True,
                    partial=has_emitted_tokens,
                ).model_dump(),
            )
        if self._runtime.sse_cancel_event.is_set():
            await _cancel_task(stream_task)
            return format_sse(
                "error",
                ErrorEventPayload(
                    code="server_shutdown",
                    message="Server is shutting down. Please retry your request.",
                    retryable=True,
                    partial=has_emitted_tokens,
                ).model_dump(),
            )
        return None

    async def _finalize_turn_frame(
        self,
        translator: GraphStreamTranslator,
        *,
        start_ts: float,
    ) -> str:
        latency_ms = int((time.perf_counter() - start_ts) * 1000)
        if self._session_factory is not None:
            audit_err_frame = await _persist_assistant_audit_log(
                self._session_factory,
                thread_id=self._thread_id,
                turn_id=self._turn_id,
                user_id=self._user_id,
                content=translator.assistant_content,
                route=translator.route,
                trace_id=self._trace_id,
                sources_json=translator.latest_sources,
                latency_ms=latency_ms,
                has_emitted_tokens=translator.has_emitted_tokens,
                metrics=self._metrics,
            )
            if audit_err_frame is not None:
                return audit_err_frame

        if self._user_messages:
            schedule_background_profile_extraction(
                bg_tasks=self._runtime.bg_tasks,
                store=self._runtime.store,
                model_router=self._runtime.model_router,
                user_id=self._user_id,
                messages=self._user_messages,
                trace_id=self._trace_id,
            )

        return format_sse(
            "done",
            DoneEventPayload(
                thread_id=self._thread_id,
                trace_id=self._trace_id,
                route=translator.route,
                stop_reason=translator.stop_reason,
                iterations=translator.iterations,
                latency_ms=latency_ms,
            ).model_dump(),
        )

    def _unexpected_producer_exit_frame(
        self,
        stream_task: asyncio.Task[None],
        *,
        has_emitted_tokens: bool,
    ) -> str:
        if not stream_task.cancelled():
            with suppress(BaseException):
                stream_task.exception()
        logger.warning(
            "그래프 프로듀서 태스크가 예기치 않게 종료됨 (thread_id=%s, cancelled=%s)",
            self._thread_id,
            stream_task.cancelled(),
        )
        return format_sse(
            "error",
            ErrorEventPayload(
                code="stream_interrupted",
                message="Response stream was interrupted before completion.",
                retryable=True,
                partial=has_emitted_tokens,
            ).model_dump(),
        )

    async def _poll_part_queue(
        self,
        *,
        part_queue: asyncio.Queue[tuple[str, Any]],
        stream_task: asyncio.Task[None],
        lock_wait_task: asyncio.Task[bool],
        cancel_wait_task: asyncio.Task[bool],
        lock_lost_event: asyncio.Event,
        has_emitted_tokens: bool,
        get_task: asyncio.Task[tuple[str, Any]] | None,
    ) -> tuple[str, Any, asyncio.Task[tuple[str, Any]] | None]:
        if get_task is not None and get_task.done():
            return ("item", get_task.result(), None)
        if get_task is None and not part_queue.empty():
            return ("item", part_queue.get_nowait(), None)
        if get_task is None and stream_task.done():
            frame = self._unexpected_producer_exit_frame(
                stream_task,
                has_emitted_tokens=has_emitted_tokens,
            )
            return ("abort", frame, None)

        active_get = get_task or asyncio.create_task(part_queue.get(), name=f"queue-get-{self._thread_id}")
        wait_set: set[asyncio.Task[Any]] = {active_get, lock_wait_task, stream_task, cancel_wait_task}
        done_tasks, _pending_tasks = await asyncio.wait(
            wait_set,
            timeout=self._config.keepalive_timeout,
            return_when=asyncio.FIRST_COMPLETED,
        )

        abort_frame = await self._check_abort_frame(
            lock_lost_event=lock_lost_event,
            stream_task=stream_task,
            has_emitted_tokens=has_emitted_tokens,
        )
        if abort_frame is not None:
            return ("abort", abort_frame, active_get)
        if not done_tasks:
            # keepalive 타임아웃이 나도 프레임 유실을 막기 위해 `active_get`을 유지한다.
            return ("keepalive", ": keepalive\n\n", active_get)
        if active_get in done_tasks:
            return ("item", active_get.result(), None)

        # 프로듀서가 종료되었으므로 이미 큐에 들어온 항목이 `active_get`으로 전달되도록 한 틱 양보한다.
        await asyncio.sleep(0)
        if active_get.done():
            return ("item", active_get.result(), None)
        await _cancel_task(active_get)
        return ("retry", None, None)

    async def event_generator(self) -> AsyncIterator[str]:
        start_ts = time.perf_counter()
        current_trace = trace_id_var.get()
        trace_token = trace_id_var.set(self._trace_id) if self._trace_id != current_trace else None
        thread_token = thread_id_var.set(self._thread_id)

        translator = GraphStreamTranslator(
            thread_id=self._thread_id,
            initial_route=self._initial_route,
            initial_iterations=self._initial_iterations,
            initial_sources=self._initial_sources,
            ttft_route_path=self._ttft_route_path,
            metrics=self._metrics,
        )

        lock_lost_event = asyncio.Event()
        heartbeat_stop_event = asyncio.Event()
        part_queue: asyncio.Queue[tuple[str, Any]] = asyncio.Queue(maxsize=32)

        heartbeat_task: asyncio.Task[None] | None = None
        stream_task: asyncio.Task[None] | None = None
        lock_wait_task: asyncio.Task[bool] | None = None
        cancel_wait_task: asyncio.Task[bool] | None = None
        get_task: asyncio.Task[tuple[str, Any]] | None = None

        try:
            start_frame = translator.maybe_status_frame("start")
            if start_frame is not None:
                yield start_frame

            heartbeat_task = asyncio.create_task(
                run_lock_heartbeat(
                    self._thread_lock,
                    self._lease,
                    lock_lost_event=lock_lost_event,
                    stop_event=heartbeat_stop_event,
                    interval_sec=self._config.heartbeat_interval,
                    safety_margin_sec=self._config.safety_margin,
                ),
                name=f"lock-heartbeat-{self._thread_id}",
            )
            stream_task = asyncio.create_task(
                self._produce_graph_stream(part_queue),
                name=f"graph-stream-{self._thread_id}",
            )
            # 프레임 루프 밖에서 장기 중단 대기 태스크를 한 번만 생성한다.
            lock_wait_task = asyncio.create_task(lock_lost_event.wait(), name=f"lock-wait-{self._thread_id}")
            cancel_wait_task = asyncio.create_task(
                self._runtime.sse_cancel_event.wait(),
                name=f"cancel-wait-{self._thread_id}",
            )

            while True:
                abort_frame = await self._check_abort_frame(
                    lock_lost_event=lock_lost_event,
                    stream_task=stream_task,
                    has_emitted_tokens=translator.has_emitted_tokens,
                )
                if abort_frame is not None:
                    yield abort_frame
                    return

                outcome, payload, get_task = await self._poll_part_queue(
                    part_queue=part_queue,
                    stream_task=stream_task,
                    lock_wait_task=lock_wait_task,
                    cancel_wait_task=cancel_wait_task,
                    lock_lost_event=lock_lost_event,
                    has_emitted_tokens=translator.has_emitted_tokens,
                    get_task=get_task,
                )
                if outcome == "abort":
                    yield str(payload)
                    return
                if outcome == "keepalive":
                    yield str(payload)
                    continue
                if outcome == "retry":
                    continue

                kind, item = payload
                if kind == "eof":
                    break
                if kind == "error":
                    yield build_stream_error_frame(
                        item,
                        thread_id=self._thread_id,
                        has_emitted_tokens=translator.has_emitted_tokens,
                        metrics=self._metrics,
                    )
                    return

                for frame in translator.translate_part(item, start_ts=start_ts):
                    yield frame

            if not translator.interrupted:
                yield await self._finalize_turn_frame(translator, start_ts=start_ts)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if isinstance(exc, DB_POOL_TIMEOUT_ERRORS):
                self._metrics.db_pool_exhausted_total.inc()
            logger.error(
                "SSE 이벤트 제너레이터에서 처리되지 않은 예외 발생 (thread_id=%s)",
                self._thread_id,
                exc_info=(type(exc), exc, exc.__traceback__),
            )
            yield format_sse(
                "error",
                ErrorEventPayload(
                    code="stream_error",
                    message="An internal error occurred while generating the response.",
                    retryable=False,
                    partial=translator.has_emitted_tokens,
                ).model_dump(),
            )
        finally:
            heartbeat_stop_event.set()
            # Starlette/anyio 레벨 트리거 취소 스코프 하에서도 프로듀서 태스크가 단 한 번만 취소되고
            # 락 해제 전에 정상 정리(DB 풀 반환·OTel trace_span 종료)를 마치도록 제한 시간 동안 보호한다.
            with anyio.move_on_after(2.0, shield=True):
                # part_queue(maxsize=32) 포화 데드락을 방지하기 위해 프로듀서 태스크를 가장 먼저 취소한다.
                await _cancel_task(stream_task)
                await _cancel_task(get_task)
                await _cancel_task(lock_wait_task)
                await _cancel_task(cancel_wait_task)
                await _cancel_task(heartbeat_task)
            with suppress(ValueError):
                thread_id_var.reset(thread_token)
            if trace_token is not None:
                with suppress(ValueError):
                    trace_id_var.reset(trace_token)

    def build_response(self) -> StreamingResponse:
        return LockReleasingStreamingResponse(
            self.event_generator(),
            thread_lock=self._thread_lock,
            lease=self._lease,
            metrics=self._metrics,
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
                "X-Trace-Id": self._trace_id,
            },
        )


async def create_sse_stream_response(
    *,
    runtime: OpsRuntime,
    thread_id: str,
    user_id: str,
    lease: LockLease,
    graph_input: Any,
    span_name: str,
    turn_id: str,
    trace_id: str,
    ops_session_factory: async_sessionmaker[AsyncSession] | None = None,
    initial_route: str = "ops_query",
    initial_iterations: int = 0,
    initial_sources: list[dict[str, Any]] | None = None,
    user_messages: list[HumanMessage] | None = None,
) -> StreamingResponse:
    runner = GuardedSseStreamRunner(
        runtime=runtime,
        thread_id=thread_id,
        user_id=user_id,
        lease=lease,
        graph_input=graph_input,
        span_name=span_name,
        turn_id=turn_id,
        trace_id=trace_id,
        ops_session_factory=ops_session_factory,
        initial_route=initial_route,
        initial_iterations=initial_iterations,
        initial_sources=initial_sources,
        user_messages=user_messages,
    )
    return runner.build_response()

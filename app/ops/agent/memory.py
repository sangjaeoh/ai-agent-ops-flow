from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from contextlib import suppress
from datetime import UTC, datetime
from typing import Any

from langchain_core.messages import AnyMessage, HumanMessage, SystemMessage
from langgraph.store.base import BaseStore

from app.ops.agent.prompts import (
    ALLOWED_PROFILE_SLOT_SET,
    ALLOWED_PROFILE_SLOTS,
    MAX_PROFILE_SLOTS,
    MAX_PROFILE_VALUE_CHARS,
    PROFILE_EXTRACTION_SYSTEM_PROMPT,
    ProfileExtractionResult,
)
from app.ops.llm import ModelRouter
from app.shared.logging import trace_id_var

logger = logging.getLogger(__name__)

PROFILE_NAMESPACE_PREFIX = "profile"
DELETE_SEARCH_LIMIT = 100
_MAX_DELETE_BATCHES = 10


def _encode_namespace_label(raw: str) -> str:
    """LangGraph Store 금지 문자('.', NUL)를 가역적으로 이스케이프하고 일반 ID는 그대로 유지한다."""
    return raw.replace("%", "%25").replace(".", "%2E").replace("\x00", "%00")


def profile_namespace(user_id: str) -> tuple[str, str]:
    """사용자 장기 프로필 슬롯용 LangGraph Store KV 네임스페이스를 반환한다."""
    return (PROFILE_NAMESPACE_PREFIX, _encode_namespace_label(user_id.strip()))


def extract_human_message_texts(messages: Sequence[Any]) -> list[str]:
    """Tool·AI·System 메시지를 제외하고 `HumanMessage` 원문 텍스트만 추출한다."""
    texts: list[str] = []
    for msg in messages:
        if not isinstance(msg, HumanMessage):
            continue
        content = getattr(msg, "content", None)
        if isinstance(content, str):
            stripped = content.strip()
            if stripped:
                texts.append(stripped)
        elif isinstance(content, list):
            parts: list[str] = []
            for block in content:
                if isinstance(block, str):
                    parts.append(block)
                elif isinstance(block, dict) and block.get("type") in (None, "", "text"):
                    text_val = block.get("text")
                    if isinstance(text_val, str):
                        parts.append(text_val)
            joined = "".join(parts).strip()
            if joined:
                texts.append(joined)
    return texts


def sanitize_profile_slots(raw: Any) -> dict[str, str]:
    """추출된 프로필 슬롯을 허용 키 5종과 값 200자 상한 기준으로 정제한다."""
    pairs: list[tuple[str, str]] = []

    if isinstance(raw, ProfileExtractionResult):
        for entry in raw.items:
            pairs.append((entry.key, entry.text))
    elif isinstance(raw, dict):
        raw_items = raw.get("items")
        if isinstance(raw_items, list):
            for entry in raw_items:
                if isinstance(entry, dict) and "key" in entry and "text" in entry:
                    pairs.append((str(entry["key"]), str(entry["text"])))
        else:
            for key, value in raw.items():
                if isinstance(value, str):
                    pairs.append((str(key), value))

    sanitized: dict[str, str] = {}
    for raw_key, raw_text in pairs:
        key = raw_key.strip()
        if key not in ALLOWED_PROFILE_SLOT_SET:
            continue
        cleaned_text = " ".join(raw_text.split()).strip()
        if not cleaned_text:
            continue
        sanitized[key] = cleaned_text[:MAX_PROFILE_VALUE_CHARS]

    return sanitized


async def get_user_memory_items(
    store: BaseStore | None,
    user_id: str,
    *,
    limit: int = MAX_PROFILE_SLOTS,
) -> list[dict[str, str]]:
    """임베딩 추론 없이 순수 KV 모드(`query=None`)로 `("profile", user_id)` 항목을 조회한다."""
    cleaned_user = user_id.strip()
    if store is None or not cleaned_user:
        return []

    raw_items = await store.asearch(
        profile_namespace(cleaned_user),
        query=None,
        limit=min(max(1, limit), MAX_PROFILE_SLOTS),
    )

    normalized: list[dict[str, str]] = []
    for item in raw_items:
        value = item.value if isinstance(item.value, dict) else {}
        text = str(value.get("text") or "").strip()
        if not text:
            continue
        updated_raw = value.get("updated_at")
        if isinstance(updated_raw, str) and updated_raw.strip():
            updated_at = updated_raw.strip()
        else:
            item_updated = getattr(item, "updated_at", None)
            updated_at = item_updated.isoformat() if isinstance(item_updated, datetime) else ""
        normalized.append(
            {
                "key": str(item.key),
                "text": text[:MAX_PROFILE_VALUE_CHARS],
                "updated_at": updated_at,
            }
        )

    normalized.sort(key=lambda entry: entry["key"])
    return normalized


async def load_profile_memories(
    store: BaseStore | None,
    user_id: str,
    *,
    limit: int = MAX_PROFILE_SLOTS,
) -> list[str]:
    """`prepare_turn`에 사용자 프로필 KV 항목을 주입하는 fail-open 로더."""
    if store is None or not user_id.strip():
        return []
    try:
        items = await get_user_memory_items(store, user_id, limit=limit)
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "프로필 메모리 조회 실패 (user_id=%s, fail-open): %s",
            user_id,
            exc,
            extra={"event": "profile_memory_load_failed", "user_id": user_id},
        )
        return []
    return [f"{item['key']}: {item['text']}" for item in items]


async def delete_user_memories(store: BaseStore | None, user_id: str) -> int:
    """순수 KV `asearch(limit=100)`와 `adelete`로 `user_id`의 프로필 슬롯을 모두 삭제한다."""
    cleaned_user = user_id.strip()
    if store is None or not cleaned_user:
        return 0

    namespace = profile_namespace(cleaned_user)
    deleted_count = 0
    for _ in range(_MAX_DELETE_BATCHES):
        items = await store.asearch(namespace, query=None, limit=DELETE_SEARCH_LIMIT)
        if not items:
            break
        for item in items:
            target_ns = getattr(item, "namespace", namespace) or namespace
            await store.adelete(target_ns, item.key)
            deleted_count += 1
        if len(items) < DELETE_SEARCH_LIMIT:
            break
    return deleted_count


async def extract_profile_slots_from_messages(
    model_router: ModelRouter,
    messages: Sequence[AnyMessage],
) -> dict[str, str]:
    """DB 커넥션 밖에서 `HumanMessage` 텍스트만으로 구조화 프로필 슬롯을 추출한다."""
    human_texts = extract_human_message_texts(messages)
    if not human_texts:
        return {}

    user_input = "\n\n".join(human_texts)
    fast_model = model_router.get_fast_model()
    extractor = fast_model.with_structured_output(ProfileExtractionResult)
    raw_result = await extractor.ainvoke(
        [
            SystemMessage(content=PROFILE_EXTRACTION_SYSTEM_PROMPT),
            HumanMessage(content=user_input),
        ]
    )
    return sanitize_profile_slots(raw_result)


async def extract_and_save_profile_memories(
    store: BaseStore | None,
    model_router: ModelRouter,
    *,
    user_id: str,
    messages: Sequence[AnyMessage],
) -> dict[str, str]:
    """`HumanMessage`에서 허용된 프로필 슬롯을 추출해 `aput(..., index=False)`로 저장한다.

    프로세스 로컬 락이나 DB advisory lock 없이 LLM 추출은 DB 커넥션 밖에서 실행하고,
    저장은 `AsyncPostgresStore.aput(..., index=False)`의 원자적 행 단위 upsert에 위임한다.
    """
    cleaned_user = user_id.strip()
    if store is None or not cleaned_user:
        return {}

    extracted = await extract_profile_slots_from_messages(model_router, messages)
    if not extracted:
        return {}

    namespace = profile_namespace(cleaned_user)
    existing_items = await store.asearch(namespace, query=None, limit=MAX_PROFILE_SLOTS)
    existing_keys = {str(item.key) for item in existing_items}

    saved: dict[str, str] = {}
    updated_at = datetime.now(tz=UTC).isoformat()
    current_slot_count = len(existing_keys)

    for key, text in extracted.items():
        if key not in existing_keys:
            if current_slot_count >= MAX_PROFILE_SLOTS:
                continue
            current_slot_count += 1
            existing_keys.add(key)
        await store.aput(
            namespace,
            key,
            {"text": text, "updated_at": updated_at},
            index=False,
        )
        saved[key] = text

    return saved


def schedule_background_profile_extraction(
    *,
    bg_tasks: set[asyncio.Task[Any]] | None,
    store: BaseStore | None,
    model_router: ModelRouter | None,
    user_id: str,
    messages: Sequence[AnyMessage],
    trace_id: str | None = None,
) -> asyncio.Task[dict[str, str]] | None:
    """턴 종료 후 백그라운드 프로필 추출 태스크를 `OpsRuntime.bg_tasks`에 등록한다(종료 시 10초 드레인)."""
    if bg_tasks is None or store is None or model_router is None or not user_id.strip():
        return None

    # Tool·AI 메시지가 백그라운드 클로저에 섞이지 않도록 HumanMessage만 먼저 추려낸다.
    human_only = [HumanMessage(content=text) for text in extract_human_message_texts(messages)]
    if not human_only:
        return None

    async def _run() -> dict[str, str]:
        token = trace_id_var.set(trace_id) if trace_id else None
        try:
            saved = await extract_and_save_profile_memories(
                store,
                model_router,
                user_id=user_id,
                messages=human_only,
            )
            if saved:
                logger.info(
                    "프로필 메모리 슬롯 %d건 저장 완료 (user_id=%s)",
                    len(saved),
                    user_id,
                    extra={
                        "event": "bg_profile_memory_saved",
                        "user_id": user_id,
                        "keys": sorted(saved.keys()),
                    },
                )
            return saved
        except asyncio.CancelledError:
            logger.info(
                "종료 드레인 중 백그라운드 프로필 추출 취소됨 (user_id=%s)",
                user_id,
                extra={"event": "bg_profile_memory_cancelled", "user_id": user_id},
            )
            raise
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "백그라운드 프로필 추출 실패 (user_id=%s, fail-open): %s",
                user_id,
                exc,
                extra={"event": "bg_profile_memory_failed", "user_id": user_id},
            )
            return {}
        finally:
            if token is not None:
                with suppress(ValueError):
                    trace_id_var.reset(token)

    task: asyncio.Task[dict[str, str]] = asyncio.create_task(
        _run(),
        name=f"bg-profile-extract-{user_id}",
    )
    bg_tasks.add(task)
    task.add_done_callback(bg_tasks.discard)
    return task


__all__ = [
    "ALLOWED_PROFILE_SLOTS",
    "ALLOWED_PROFILE_SLOT_SET",
    "DELETE_SEARCH_LIMIT",
    "MAX_PROFILE_SLOTS",
    "MAX_PROFILE_VALUE_CHARS",
    "PROFILE_NAMESPACE_PREFIX",
    "delete_user_memories",
    "extract_and_save_profile_memories",
    "extract_human_message_texts",
    "extract_profile_slots_from_messages",
    "get_user_memory_items",
    "load_profile_memories",
    "profile_namespace",
    "sanitize_profile_slots",
    "schedule_background_profile_extraction",
]

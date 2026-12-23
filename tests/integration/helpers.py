from __future__ import annotations

import asyncio
import socket
import time
from typing import Any

from app.knowledge.common.config import RetrievalSettings
from app.ops.common.config import OpsSettings
from app.shared.broker.rabbitmq import declare_knowledge_topology

ADMIN_HEADERS = {"X-Admin-Key": "dev-admin-key"}
INTERNAL_TOKEN = "test-internal-token"
INTERNAL_AUTH_HEADERS = {"Authorization": f"Bearer {INTERNAL_TOKEN}"}
SCENARIO2_QUERY = "사내 규정 제4조 2항 경비 한도랑 방금 총무팀이 공지 게시판에 올린 12월 회식 예외 안내 알려줘."


def get_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def make_ops_settings(ops_dsn: str) -> OpsSettings:
    return OpsSettings(
        app_env="local",
        ops_db_dsn=ops_dsn,
        admin_api_key="dev-admin-key",
        internal_api_token=INTERNAL_TOKEN,
        retrieval_service_url="http://retrieval-test",
        langfuse_public_key="",
        langfuse_secret_key="",
    )


def make_retrieval_settings(
    knowledge_dsn: str,
    *,
    allow_eval_search_mode: bool = True,
) -> RetrievalSettings:
    return RetrievalSettings(
        app_env="local",
        knowledge_db_dsn=knowledge_dsn,
        internal_api_token=INTERNAL_TOKEN,
        allow_eval_search_mode=allow_eval_search_mode,
        litellm_ml_base_url="http://mock-litellm:4000",
        litellm_master_key="dev-litellm-master-key",
    )


async def wait_until(
    predicate: Any,
    *,
    timeout_sec: float = 5.0,
    interval_sec: float = 0.05,
    description: str = "condition",
) -> Any:
    deadline = time.perf_counter() + timeout_sec
    last_val: Any = None
    while time.perf_counter() < deadline:
        last_val = await predicate()
        if last_val:
            return last_val
        await asyncio.sleep(interval_sec)
    raise AssertionError(f"Timed out after {timeout_sec:.1f}s waiting for {description} (last={last_val!r})")


async def get_queue_one_message(amqp_url: str, queue_name: str, *, timeout_sec: float = 5.0) -> Any:
    import aio_pika

    conn = await aio_pika.connect_robust(amqp_url, timeout=5.0)
    try:
        ch = await conn.channel()
        topology = await declare_knowledge_topology(ch)
        queue = topology[queue_name]
        deadline = time.perf_counter() + timeout_sec
        while time.perf_counter() < deadline:
            msg = await queue.get(fail=False)
            if msg is not None:
                await msg.ack()
                return msg
            await asyncio.sleep(0.05)
        raise AssertionError(f"No message appeared in queue '{queue_name}' within {timeout_sec:.1f}s")
    finally:
        await conn.close()

from __future__ import annotations

from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from langchain_core.messages import AIMessageChunk

from app.ops.auth import get_current_user, require_admin_key, validate_auth_settings
from app.ops.config import OpsSettings
from app.ops.errors import ApiError
from app.ops.llm import ModelRouter
from app.ops.main import create_app
from app.shared.content import (
    compute_content_hash,
    format_board_post_content,
    normalize_content,
)
from app.shared.errors import register_common_error_handlers
from app.shared.events import (
    MAX_EVENT_PAYLOAD_BYTES,
    ROUTING_KEY_DELETE,
    ROUTING_KEY_UPSERT,
    EventPayload,
    EventPayloadTooLargeError,
    KnowledgeSyncEvent,
    serialize_event_checked,
)
from tests.conftest import FakeStreamingChatModel


class TestSharedEventsAndContent:
    def test_content_helpers_and_event_200kib_boundary(self) -> None:
        assert normalize_content(" line1  \r\nline2\t\r") == "line1\nline2"
        formatted = format_board_post_content(
            title="공지",
            department="총무팀",
            category="NOTICE",
            content="본문",
        )
        assert formatted == "공지\n[총무팀/NOTICE]\n본문"
        assert len(compute_content_hash(formatted)) == 64

        delete_evt = KnowledgeSyncEvent(
            source_type="POLICY_DOC",
            source_key="POL-EXPENSE",
            source_record_id=1,
            source_version=2,
            op_type="DELETE",
            op_rank=1,
            content_hash=None,
            trace_id="0" * 32,
            payload=None,
        )
        assert delete_evt.routing_key == ROUTING_KEY_DELETE
        assert len(serialize_event_checked(delete_evt)) <= MAX_EVENT_PAYLOAD_BYTES

        base_upsert = KnowledgeSyncEvent(
            source_type="BOARD_POST",
            source_key="10",
            source_record_id=10,
            source_version=1,
            op_type="UPSERT",
            op_rank=0,
            content_hash=compute_content_hash("x"),
            trace_id="a" * 32,
            payload=EventPayload(title="제목", body=""),
        )
        assert base_upsert.routing_key == ROUTING_KEY_UPSERT
        overhead = len(serialize_event_checked(base_upsert))

        exact_fit = base_upsert.model_copy(
            update={"payload": EventPayload(title="제목", body="a" * (MAX_EVENT_PAYLOAD_BYTES - overhead))}
        )
        assert len(serialize_event_checked(exact_fit)) == MAX_EVENT_PAYLOAD_BYTES

        one_byte_over = base_upsert.model_copy(
            update={"payload": EventPayload(title="제목", body="a" * (MAX_EVENT_PAYLOAD_BYTES - overhead + 1))}
        )
        with pytest.raises(EventPayloadTooLargeError) as exc_info:
            serialize_event_checked(one_byte_over)
        assert exc_info.value.actual_bytes == MAX_EVENT_PAYLOAD_BYTES + 1


class TestAuthAndFailClosed:
    def test_production_startup_fails_closed_for_default_user_id_and_dev_secrets(self) -> None:
        valid_prod = OpsSettings(
            app_env="production",
            default_user_id="",
            admin_api_key="prod-admin-secret",
            internal_api_token="prod-internal-secret",
            mcp_enabled=True,
            mcp_api_token="prod-mcp-secret",
            litellm_master_key="prod-litellm-secret",
            ops_db_dsn="postgresql://ops_api_rw:StrongOpsPass99@db.prod.internal:5432/ops_flow",
            redis_lock_url="redis://:StrongRedisPass99@redis.prod.internal:6379/0",
        )
        validate_auth_settings(valid_prod)

        # When MCP is disabled, default MCP_API_TOKEN does not block startup
        validate_auth_settings(valid_prod.model_copy(update={"mcp_enabled": False, "mcp_api_token": "dev-mcp-secret"}))

        with pytest.raises(RuntimeError, match="DEFAULT_USER_ID"):
            validate_auth_settings(valid_prod.model_copy(update={"default_user_id": "EMP-001"}))

        for field_name, env_name in (
            ("admin_api_key", "ADMIN_API_KEY"),
            ("internal_api_token", "INTERNAL_API_TOKEN"),
            ("mcp_api_token", "MCP_API_TOKEN"),
            ("litellm_master_key", "LITELLM_MASTER_KEY"),
        ):
            with pytest.raises(RuntimeError, match=env_name):
                validate_auth_settings(valid_prod.model_copy(update={field_name: "dev-secret"}))
            with pytest.raises(RuntimeError, match=env_name):
                validate_auth_settings(valid_prod.model_copy(update={field_name: "   "}))

    async def test_production_app_lifespan_fails_closed(self) -> None:
        prod_settings = OpsSettings(app_env="production", default_user_id="EMP-001")
        app = create_app(settings=prod_settings, open_db_pool=False, open_redis=False)
        with pytest.raises(RuntimeError, match="DEFAULT_USER_ID"):
            async with app.router.lifespan_context(app):
                pass

    def test_production_get_current_user_and_admin_key_raise_structured_api_error(self) -> None:
        prod_settings = OpsSettings(
            app_env="production",
            default_user_id="",
            admin_api_key="super-secret",
            internal_api_token="prod-internal",
            mcp_api_token="prod-mcp",
            litellm_master_key="prod-litellm",
            ops_db_dsn="postgresql://ops_api_rw:StrongOpsPass99@db.prod.internal:5432/ops_flow",
            redis_lock_url="redis://:StrongRedisPass99@redis.prod.internal:6379/0",
        )
        validate_auth_settings(prod_settings)

        for missing in (None, "   "):
            with pytest.raises(ApiError) as exc_info:
                get_current_user(x_user_id=missing, settings=prod_settings)
            assert exc_info.value.status_code == 401
            assert exc_info.value.code == "unauthorized"

        assert get_current_user(x_user_id="EMP-007", settings=prod_settings) == "EMP-007"

        require_admin_key(x_admin_key="super-secret", settings=prod_settings)
        for bad_key in (None, "", "wrong-key"):
            with pytest.raises(ApiError) as exc_info:
                require_admin_key(x_admin_key=bad_key, settings=prod_settings)
            assert exc_info.value.status_code == 401
            assert exc_info.value.code == "unauthorized"

    def test_local_get_current_user_falls_back_to_default(self) -> None:
        local_settings = OpsSettings(app_env="local", default_user_id="EMP-001")
        assert get_current_user(x_user_id=None, settings=local_settings) == "EMP-001"
        assert get_current_user(x_user_id="  EMP-003 ", settings=local_settings) == "EMP-003"

    def test_get_current_user_rejects_overlong_and_control_characters_with_400(self) -> None:
        local_settings = OpsSettings(app_env="local", default_user_id="EMP-001")
        assert get_current_user(x_user_id="U" * 64, settings=local_settings) == "U" * 64

        for bad_user in ("U" * 65, "EMP\n001", "EMP\x001", "EMP\x7f1", "EMP\t001"):
            with pytest.raises(ApiError) as exc_info:
                get_current_user(x_user_id=bad_user, settings=local_settings)
            assert exc_info.value.status_code == 400
            assert exc_info.value.code == "bad_request"

    def test_require_admin_key_strips_whitespace_and_rejects_blank(self) -> None:
        prod_settings = OpsSettings(
            app_env="production",
            default_user_id="",
            admin_api_key="super-secret",
            internal_api_token="prod-internal",
            mcp_api_token="prod-mcp",
            litellm_master_key="prod-litellm",
            ops_db_dsn="postgresql://ops_api_rw:StrongOpsPass99@db.prod.internal:5432/ops_flow",
            redis_lock_url="redis://:StrongRedisPass99@redis.prod.internal:6379/0",
        )
        require_admin_key(x_admin_key="  super-secret  ", settings=prod_settings)
        for bad_key in (None, "", "   ", "wrong-key"):
            with pytest.raises(ApiError) as exc_info:
                require_admin_key(x_admin_key=bad_key, settings=prod_settings)
            assert exc_info.value.status_code == 401
            assert exc_info.value.code == "unauthorized"

    async def test_unhandled_exception_returns_json_500_without_leaking_details(
        self,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        app = FastAPI()
        register_common_error_handlers(app)

        @app.get("/boom")
        async def boom() -> None:
            raise RuntimeError("postgresql://ops_api_rw:leak_secret_pw@db:5432/ops_flow")

        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        with caplog.at_level("ERROR"):
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                resp = await client.get("/boom")

        assert resp.status_code == 500
        assert resp.json() == {
            "code": "internal_error",
            "detail": "An internal server error occurred.",
        }
        assert "leak_secret_pw" not in resp.text
        assert any("Unhandled exception" in rec.message for rec in caplog.records)

    async def test_chat_history_rejects_overlong_thread_id_with_422(self) -> None:
        settings = OpsSettings(app_env="local", mcp_enabled=False, langfuse_public_key="", langfuse_secret_key="")
        app = create_app(settings=settings, open_db_pool=False, open_redis=False)
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                resp = await client.get(f"/api/v1/chat/history/{'t' * 65}")
        assert resp.status_code == 422
        assert resp.json()["code"] == "validation_error"


class TestSmokeLitellmScript:
    async def test_smoke_litellm_script_logic_with_mock_models(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from scripts import smoke_litellm

        fake_settings = OpsSettings(
            litellm_llm_base_url="http://localhost:4000/v1",
            litellm_master_key="dev-litellm-master-key",
            langfuse_public_key="",
            langfuse_secret_key="",
        )
        fake_fast = FakeStreamingChatModel(
            route_result="simple",
            model_name="gemini/gemini-3.5-flash-lite",
            chunks=[
                AIMessageChunk(content=[{"type": "reasoning_content", "text": "HIDDEN_RC"}]),
                AIMessageChunk(content=[{"type": "text", "text": "정상 응답입니다."}]),
            ],
        )
        fake_main = FakeStreamingChatModel(
            route_result="ops_query",
            model_name="gemini/gemini-4-hydrogen",
            tool_calls_to_emit=[
                {
                    "id": "call_1__thought__sig",
                    "name": "lookup_expense_policy",
                    "args": {"doc_code": "POL-EXPENSE"},
                }
            ],
            chunks=[
                AIMessageChunk(content=[{"type": "redacted_thinking", "text": "HIDDEN_RT"}]),
                AIMessageChunk(content=[{"type": "text", "text": "팀 회식비 한도는 1인당 월 50,000원입니다."}]),
            ],
        )
        fake_main_fallback = FakeStreamingChatModel(
            route_result="ops_query",
            model_name="gemini/gemini-3.1-flash-lite",
            chunks=[
                AIMessageChunk(content=[{"type": "redacted_thinking", "text": "HIDDEN_FB_RT"}]),
                AIMessageChunk(
                    content=[{"type": "text", "text": "POL-EXPENSE 회식비 한도는 1인당 월 50,000원입니다."}]
                ),
            ],
        )
        fake_fallback = FakeStreamingChatModel(
            route_result="simple",
            model_name="gemini/gemini-3.5-flash-lite",
            chunks=[AIMessageChunk(content=[{"type": "text", "text": "OK"}])],
        )

        class FakeRouter(ModelRouter):
            def get_model(self, alias: str) -> Any:
                if alias == smoke_litellm.MAIN_FALLBACK_ALIAS:
                    return fake_main_fallback
                if alias == smoke_litellm.FALLBACK_TEST_ALIAS:
                    return fake_fallback
                return super().get_model(alias)

        monkeypatch.setattr(smoke_litellm, "get_ops_settings", lambda: fake_settings)
        monkeypatch.setattr(
            smoke_litellm,
            "ModelRouter",
            lambda s: FakeRouter(s, fast_model=fake_fast, main_model=fake_main),
        )
        assert await smoke_litellm.run_smoke() == 0

        # Step 5 must fail if fallback resolves only to the logical alias "ops-fast" (broken header attribution)
        bad_alias_fallback = FakeStreamingChatModel(
            route_result="simple",
            model_name="ops-fast",
            chunks=[AIMessageChunk(content=[{"type": "text", "text": "OK"}])],
        )

        class BrokenFallbackRouter(ModelRouter):
            def get_model(self, alias: str) -> Any:
                if alias == smoke_litellm.MAIN_FALLBACK_ALIAS:
                    return fake_main_fallback
                if alias == smoke_litellm.FALLBACK_TEST_ALIAS:
                    return bad_alias_fallback
                return super().get_model(alias)

        monkeypatch.setattr(
            smoke_litellm,
            "ModelRouter",
            lambda s: BrokenFallbackRouter(s, fast_model=fake_fast, main_model=fake_main),
        )
        with pytest.raises(RuntimeError, match="resolved fallback model name"):
            await smoke_litellm.run_smoke()

        empty_key_settings = OpsSettings(litellm_master_key="")
        monkeypatch.setattr(smoke_litellm, "get_ops_settings", lambda: empty_key_settings)
        assert await smoke_litellm.run_smoke() == 1

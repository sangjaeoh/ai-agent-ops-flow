from __future__ import annotations

from typing import Any, get_args

import httpx
import pytest
from fastapi import FastAPI
from fastapi.routing import APIRoute

from app.knowledge.api.main import create_retrieval_app
from app.knowledge.common.config import RetrievalSettings
from app.ops.api.chat.sse_protocol import SseEventName
from app.ops.api.core.auth import get_current_user, require_admin_key, validate_auth_settings
from app.ops.api.main import create_app
from app.ops.common.config import OpsSettings
from app.shared.contracts.content import (
    compute_content_hash,
    format_board_post_content,
    normalize_content,
)
from app.shared.contracts.events import (
    MAX_EVENT_PAYLOAD_BYTES,
    ROUTING_KEY_DELETE,
    ROUTING_KEY_UPSERT,
    EventPayload,
    EventPayloadTooLargeError,
    KnowledgeSyncEvent,
    serialize_event_checked,
)
from app.shared.http.errors import ApiError, register_common_error_handlers
from app.shared.http.middleware import SecurityHeadersMiddleware


def _collect_recursive_dep_names(dependant: Any) -> set[str]:
    names: set[str] = set()
    for dep in dependant.dependencies:
        if dep.call is not None:
            names.add(getattr(dep.call, "__name__", repr(dep.call)))
        names.update(_collect_recursive_dep_names(dep))
    return names


def _collect_api_route_deps(app: FastAPI) -> dict[tuple[str, str], set[str]]:
    found: dict[tuple[str, str], set[str]] = {}

    def _register(route: APIRoute, path: str, dependant: Any) -> None:
        deps = _collect_recursive_dep_names(dependant)
        for method in sorted(route.methods or ()):
            if method in {"HEAD", "OPTIONS"}:
                continue
            found[(method, path)] = deps

    def _walk(routes: list[Any], prefix: str = "") -> None:
        for route in routes:
            if isinstance(route, APIRoute):
                _register(route, prefix + route.path, route.dependant)
            elif hasattr(route, "effective_candidates"):
                for ctx in route.effective_candidates():
                    orig = getattr(ctx, "original_route", None)
                    if isinstance(orig, APIRoute):
                        eff_dep = getattr(ctx, "dependant", None) or orig.dependant
                        _register(orig, getattr(ctx, "path", prefix + orig.path), eff_dep)
            elif hasattr(route, "original_router"):
                sub_prefix = prefix + getattr(getattr(route, "include_context", None), "prefix", "")
                _walk(list(route.original_router.routes), sub_prefix)

    _walk(list(app.routes))
    return found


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
        assert any(
            "처리되지 않은 HTTP 예외 발생" in rec.message and getattr(rec, "event", None) == "unhandled_http_error"
            for rec in caplog.records
        )

    async def test_chat_history_rejects_overlong_thread_id_with_422(self) -> None:
        settings = OpsSettings(app_env="local", mcp_enabled=False, langfuse_public_key="", langfuse_secret_key="")
        app = create_app(settings=settings, open_db_pool=False, open_redis=False)
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                resp = await client.get(f"/api/v1/chat/history/{'t' * 65}")
        assert resp.status_code == 422
        assert resp.json()["code"] == "validation_error"

    async def test_chat_threads_rejects_out_of_range_limit_with_422(self) -> None:
        settings = OpsSettings(app_env="local", mcp_enabled=False, langfuse_public_key="", langfuse_secret_key="")
        app = create_app(settings=settings, open_db_pool=False, open_redis=False)
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                for bad_limit in (0, -1, 101):
                    resp = await client.get(f"/api/v1/chat/threads?limit={bad_limit}")
                    assert resp.status_code == 422
                    assert resp.json()["code"] == "validation_error"

    def test_all_api_routes_auth_dependencies_csp_middleware_and_sse_contract(self) -> None:
        ops_app = create_app(
            settings=OpsSettings(_env_file=None, app_env="local"),
            open_db_pool=False,
            open_redis=False,
        )
        ops_routes = _collect_api_route_deps(ops_app)
        expected_ops_guards: dict[tuple[str, str], set[str]] = {
            ("GET", "/"): set(),
            ("GET", "/health"): set(),
            ("GET", "/ready"): set(),
            ("GET", "/metrics"): set(),
            ("GET", "/api/v1/posts"): set(),
            ("GET", "/api/v1/policies"): set(),
            ("GET", "/api/v1/rag/sync-status"): set(),
            ("POST", "/api/v1/chat/stream"): {"get_current_user", "require_not_draining"},
            ("POST", "/api/v1/chat/resume"): {"get_current_user", "require_not_draining"},
            ("GET", "/api/v1/chat/threads"): {"get_current_user"},
            ("GET", "/api/v1/chat/history/{thread_id}"): {"get_current_user"},
            ("POST", "/api/v1/posts"): {"require_admin_key"},
            ("PUT", "/api/v1/posts/{post_id}"): {"require_admin_key"},
            ("DELETE", "/api/v1/posts/{post_id}"): {"require_admin_key"},
            ("POST", "/api/v1/policies"): {"require_admin_key"},
            ("DELETE", "/api/v1/policies/{doc_code}"): {"require_admin_key"},
        }
        assert set(ops_routes.keys()) == set(expected_ops_guards.keys())
        for route_key, required_deps in expected_ops_guards.items():
            assert required_deps <= ops_routes[route_key], (
                f"Route {route_key} missing required dependencies {required_deps - ops_routes[route_key]}"
            )
        assert any(m.cls is SecurityHeadersMiddleware for m in ops_app.user_middleware)

        ret_app = create_retrieval_app(
            settings=RetrievalSettings(_env_file=None, app_env="local"),
            open_db_pool=False,
        )
        ret_routes = _collect_api_route_deps(ret_app)
        expected_ret_guards: dict[tuple[str, str], set[str]] = {
            ("GET", "/health"): set(),
            ("GET", "/ready"): set(),
            ("POST", "/v1/search"): {"require_internal_token"},
            ("GET", "/v1/sync-status"): {"require_internal_token"},
        }
        assert set(ret_routes.keys()) == set(expected_ret_guards.keys())
        for route_key, required_deps in expected_ret_guards.items():
            assert required_deps <= ret_routes[route_key], (
                f"Retrieval route {route_key} missing required dependencies {required_deps - ret_routes[route_key]}"
            )

        assert set(get_args(SseEventName)) == {
            "status",
            "token",
            "sources",
            "approval_required",
            "done",
            "error",
        }

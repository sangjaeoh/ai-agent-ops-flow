from __future__ import annotations

import uuid
from contextlib import asynccontextmanager
from typing import Any, get_args

import httpx
import pytest
from fastapi import FastAPI
from fastapi.routing import APIRoute

from app.knowledge.api.main import create_retrieval_app
from app.knowledge.common.config import RetrievalSettings
from app.ops.api.chat.sse_protocol import SseEventName
from app.ops.api.core.auth import get_current_user, require_operator, validate_auth_settings
from app.ops.api.domain.identity import ActorRole, CurrentUser, EmploymentStatus, UserStatus
from app.ops.api.main import create_app
from app.ops.common.config import OpsSettings
from app.shared.contracts import ids as ids_module
from app.shared.contracts.content import (
    compute_content_hash,
    format_board_post_content,
    normalize_content,
)
from app.shared.contracts.events import (
    MAX_EVENT_PAYLOAD_BYTES,
    ROUTING_KEY_DELETE,
    ROUTING_KEY_UPSERT,
    EventMetadata,
    EventPayload,
    EventPayloadTooLargeError,
    KnowledgeSyncEvent,
    serialize_event_checked,
)
from app.shared.contracts.ids import new_uuidv7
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


def _make_fake_session_factory(rows_by_key: dict[str, Any]) -> Any:
    class _FakeResult:
        def __init__(self, row: Any) -> None:
            self._row = row

        def one_or_none(self) -> Any:
            return self._row

    class _FakeSession:
        async def execute(self, stmt: Any) -> _FakeResult:
            compiled = stmt.compile()
            key = next(iter(compiled.params.values()), "")
            return _FakeResult(rows_by_key.get(str(key)))

    @asynccontextmanager
    async def _factory() -> Any:
        yield _FakeSession()

    return _factory


def _sample_current_user(*, role: ActorRole = ActorRole.MEMBER) -> CurrentUser:
    return CurrentUser(
        id=new_uuidv7(),
        user_key="EMP-001" if role == ActorRole.MEMBER else "EMP-002",
        display_name="김민수" if role == ActorRole.MEMBER else "이서연",
        actor_role=role,
        employee_id=new_uuidv7(),
        emp_code="EMP-001" if role == ActorRole.MEMBER else "EMP-002",
        employment_status=EmploymentStatus.ACTIVE,
    )


class TestUuidV7Generator:
    def test_uuidv7_rfc9562_monotonic_overflow_and_clock_regression(self, monkeypatch: pytest.MonkeyPatch) -> None:
        u = new_uuidv7()
        assert u.version == 7
        assert u.variant == uuid.RFC_4122

        # Same-millisecond strict monotonicity + 4096 counter overflow advances timestamp by +1ms
        monkeypatch.setattr(ids_module, "_last_ms", 0)
        monkeypatch.setattr(ids_module, "_counter", 0)
        fixed_ms = 1_767_225_600_000
        monkeypatch.setattr(ids_module.time, "time_ns", lambda: fixed_ms * 1_000_000)

        generated = [new_uuidv7() for _ in range(4098)]
        assert generated == sorted(generated)
        assert len(set(generated)) == 4098
        assert all(item.version == 7 and item.variant == uuid.RFC_4122 for item in generated)
        # First 4096 share fixed_ms; 4097th overflows to fixed_ms + 1 with counter 0
        assert (generated[0].int >> 80) == fixed_ms
        assert (generated[4095].int >> 80) == fixed_ms
        assert (generated[4096].int >> 80) == fixed_ms + 1
        assert ((generated[4096].int >> 64) & 0x0FFF) == 0

        # Clock regression (now_ms < _last_ms) keeps _last_ms and stays strictly monotonic
        monkeypatch.setattr(ids_module.time, "time_ns", lambda: (fixed_ms - 5000) * 1_000_000)
        regressed_1 = new_uuidv7()
        regressed_2 = new_uuidv7()
        assert generated[-1] < regressed_1 < regressed_2
        assert (regressed_1.int >> 80) >= fixed_ms + 1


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
            source_version=2,
            op_type="DELETE",
            op_rank=1,
            content_hash=None,
            trace_id="0" * 32,
            payload=None,
        )
        assert delete_evt.event_id.version == 7
        assert delete_evt.routing_key == ROUTING_KEY_DELETE
        assert len(serialize_event_checked(delete_evt)) <= MAX_EVENT_PAYLOAD_BYTES

        post_uuid = str(new_uuidv7())
        base_upsert = KnowledgeSyncEvent(
            source_type="BOARD_POST",
            source_key=post_uuid,
            source_version=1,
            op_type="UPSERT",
            op_rank=0,
            content_hash=compute_content_hash("x"),
            trace_id="a" * 32,
            payload=EventPayload(
                title="제목",
                body="",
                metadata=EventMetadata(dept_code="GA", department_name="총무팀", category="NOTICE"),
            ),
        )
        assert base_upsert.routing_key == ROUTING_KEY_UPSERT
        overhead = len(serialize_event_checked(base_upsert))

        exact_fit = base_upsert.model_copy(
            update={
                "payload": EventPayload(
                    title="제목",
                    body="a" * (MAX_EVENT_PAYLOAD_BYTES - overhead),
                    metadata=EventMetadata(dept_code="GA", department_name="총무팀", category="NOTICE"),
                )
            }
        )
        assert len(serialize_event_checked(exact_fit)) == MAX_EVENT_PAYLOAD_BYTES

        one_byte_over = base_upsert.model_copy(
            update={
                "payload": EventPayload(
                    title="제목",
                    body="a" * (MAX_EVENT_PAYLOAD_BYTES - overhead + 1),
                    metadata=EventMetadata(dept_code="GA", department_name="총무팀", category="NOTICE"),
                )
            }
        )
        with pytest.raises(EventPayloadTooLargeError) as exc_info:
            serialize_event_checked(one_byte_over)
        assert exc_info.value.actual_bytes == MAX_EVENT_PAYLOAD_BYTES + 1


class TestAuthAndFailClosed:
    def test_production_startup_fails_closed_for_default_user_id_and_dev_secrets(self) -> None:
        valid_prod = OpsSettings(
            app_env="production",
            default_user_id="",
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

    async def test_get_current_user_validation_fallback_inactive_and_require_operator(
        self,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        from types import SimpleNamespace

        active_uid = new_uuidv7()
        active_emp_id = new_uuidv7()
        inactive_uid = new_uuidv7()
        op_uid = new_uuidv7()
        session_factory = _make_fake_session_factory(
            {
                "EMP-001": SimpleNamespace(
                    id=active_uid,
                    user_key="EMP-001",
                    display_name="김민수",
                    actor_role=ActorRole.MEMBER.value,
                    status=UserStatus.ACTIVE.value,
                    employee_id=active_emp_id,
                    emp_code="EMP-001",
                    employment_status=EmploymentStatus.ACTIVE.value,
                ),
                "EMP-002": SimpleNamespace(
                    id=op_uid,
                    user_key="EMP-002",
                    display_name="이서연",
                    actor_role=ActorRole.OPERATOR.value,
                    status=UserStatus.ACTIVE.value,
                    employee_id=None,
                    emp_code=None,
                    employment_status=None,
                ),
                "INACTIVE-1": SimpleNamespace(
                    id=inactive_uid,
                    user_key="INACTIVE-1",
                    display_name="비활성 사용자",
                    actor_role=ActorRole.MEMBER.value,
                    status=UserStatus.INACTIVE.value,
                    employee_id=None,
                    emp_code=None,
                    employment_status=None,
                ),
            }
        )
        prod_settings = OpsSettings(
            app_env="production",
            default_user_id="",
            internal_api_token="prod-internal",
            mcp_api_token="prod-mcp",
            litellm_master_key="prod-litellm",
            ops_db_dsn="postgresql://ops_api_rw:StrongOpsPass99@db.prod.internal:5432/ops_flow",
            redis_lock_url="redis://:StrongRedisPass99@redis.prod.internal:6379/0",
        )
        local_settings = OpsSettings(app_env="local", default_user_id="EMP-001")

        # 400 bad_request for overlong (including space-only/padded) or control chars
        for bad_user in (
            "U" * 65,
            " " * 65,
            "  " + "U" * 64 + "  ",
            "EMP\n001",
            "EMP\x001",
            "EMP\x7f1",
            "EMP\t001",
            "EMP-001\t",
            "\x0bEMP-001",
            "EMP-001\x1f",
            "\t",
            "\x1f",
        ):
            for settings_case in (local_settings, prod_settings):
                with pytest.raises(ApiError) as exc_info:
                    await get_current_user(
                        x_user_id=bad_user,
                        settings=settings_case,
                        session_factory=session_factory,
                    )
                assert exc_info.value.status_code == 400
                assert exc_info.value.code == "bad_request"

        # 401 unauthorized in production when missing/blank or unknown user_key
        for missing in (None, "   ", "UNKNOWN-USER"):
            with pytest.raises(ApiError) as exc_info:
                await get_current_user(
                    x_user_id=missing,
                    settings=prod_settings,
                    session_factory=session_factory,
                )
            assert exc_info.value.status_code == 401
            assert exc_info.value.code == "unauthorized"

        # Local fallback resolves DEFAULT_USER_ID
        resolved_local = await get_current_user(
            x_user_id=None,
            settings=local_settings,
            session_factory=session_factory,
        )
        assert resolved_local.id == active_uid
        assert resolved_local.user_key == "EMP-001"
        assert resolved_local.actor_role == ActorRole.MEMBER
        assert resolved_local.emp_code == "EMP-001"
        assert resolved_local.employment_status == EmploymentStatus.ACTIVE

        # 403 user_inactive on INACTIVE user + structured auth_user_rejected log
        with caplog.at_level("WARNING"), pytest.raises(ApiError) as inactive_exc:
            await get_current_user(
                x_user_id="INACTIVE-1",
                settings=local_settings,
                session_factory=session_factory,
            )
        assert inactive_exc.value.status_code == 403
        assert inactive_exc.value.code == "user_inactive"
        assert any(getattr(rec, "event", None) == "auth_user_rejected" for rec in caplog.records)

        # require_operator rejects MEMBER with 403 operator_required, allows OPERATOR
        with pytest.raises(ApiError) as op_exc:
            require_operator(resolved_local)
        assert op_exc.value.status_code == 403
        assert op_exc.value.code == "operator_required"

        resolved_op = await get_current_user(
            x_user_id="  EMP-002 ",
            settings=prod_settings,
            session_factory=session_factory,
        )
        assert require_operator(resolved_op) == resolved_op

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
        assert resp.headers["content-type"].startswith("application/problem+json")
        body = resp.json()
        assert body["type"] == "urn:ops-flow:error:internal_error"
        assert body["title"] == "Internal Server Error"
        assert body["status"] == 500
        assert body["code"] == "internal_error"
        assert body["detail"] == "An internal server error occurred."
        assert body["instance"] == "/boom"
        assert body["trace_id"] == resp.headers["x-trace-id"]
        assert "leak_secret_pw" not in resp.text
        assert any(
            "처리되지 않은 HTTP 예외 발생" in rec.message and getattr(rec, "event", None) == "unhandled_http_error"
            for rec in caplog.records
        )

    async def test_chat_history_rejects_non_uuid_and_overlong_thread_id_with_422(self) -> None:
        settings = OpsSettings(app_env="local", mcp_enabled=False, langfuse_public_key="", langfuse_secret_key="")
        app = create_app(settings=settings, open_db_pool=False, open_redis=False)
        app.dependency_overrides[get_current_user] = lambda: _sample_current_user()
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                for bad_tid in ("not-a-uuid", "t" * 65):
                    resp = await client.get(f"/api/v1/chat/history/{bad_tid}")
                    assert resp.status_code == 422
                    assert resp.json()["code"] == "validation_error"

    async def test_chat_threads_rejects_out_of_range_limit_with_422(self) -> None:
        settings = OpsSettings(app_env="local", mcp_enabled=False, langfuse_public_key="", langfuse_secret_key="")
        app = create_app(settings=settings, open_db_pool=False, open_redis=False)
        app.dependency_overrides[get_current_user] = lambda: _sample_current_user()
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
            ("GET", "/api/v1/departments"): {"get_current_user"},
            ("GET", "/api/v1/users/me"): {"get_current_user"},
            ("GET", "/api/v1/users"): {"get_current_user"},
            ("GET", "/api/v1/posts"): set(),
            ("GET", "/api/v1/posts/{post_id}"): set(),
            ("GET", "/api/v1/policies"): set(),
            ("GET", "/api/v1/policies/{doc_code}"): set(),
            ("GET", "/api/v1/rag/sync-status"): set(),
            ("POST", "/api/v1/chat/stream"): {"get_current_user", "require_not_draining"},
            ("POST", "/api/v1/chat/resume"): {"get_current_user", "require_not_draining"},
            ("GET", "/api/v1/chat/threads"): {"get_current_user"},
            ("GET", "/api/v1/chat/history/{thread_id}"): {"get_current_user"},
            ("POST", "/api/v1/posts"): {"get_current_user", "require_operator"},
            ("PUT", "/api/v1/posts/{post_id}"): {"get_current_user", "require_operator"},
            ("DELETE", "/api/v1/posts/{post_id}"): {"get_current_user", "require_operator"},
            ("POST", "/api/v1/policies"): {"get_current_user", "require_operator"},
            ("DELETE", "/api/v1/policies/{doc_code}"): {"get_current_user", "require_operator"},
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

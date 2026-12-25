from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from pydantic import ValidationError

from app.knowledge.api.main import create_retrieval_app
from app.knowledge.common.config import RetrievalSettings
from app.ops.api.chat.schemas import ChatHistoryCursorRequest, ChatResumeRequest, ChatStreamRequest
from app.ops.api.core.auth import get_current_user
from app.ops.api.core.cursor import (
    MAX_CURSOR_LENGTH,
    InvalidCursorError,
    decode_cursor,
    decode_timestamp_uuid_cursor,
    derive_cursor_signing_key,
    encode_cursor,
    encode_timestamp_uuid_cursor,
)
from app.ops.api.domain.identity import ActorRole, CurrentUser, EmploymentStatus
from app.ops.api.main import create_app
from app.ops.api.policies.schemas import PolicyCreateRequest, PolicyPageResponse, PolicyResponse
from app.ops.api.posts.schemas import PostCreateRequest, PostListRequest, PostPageResponse, PostResponse
from app.ops.common.config import OpsSettings
from app.shared.contracts.ids import new_uuidv7
from app.shared.contracts.retrieval import KnowledgeSyncStatusResponse, SearchRequest, SyncStatusRequest
from app.shared.http.errors import register_common_error_handlers
from app.shared.http.middleware import SecurityHeadersMiddleware, TraceIdMiddleware
from app.shared.http.schemas import (
    PROBLEM_JSON_MEDIA_TYPE,
    BaseRequest,
    BaseResponse,
    CursorPageRequest,
    CursorPageResponse,
    ListResponse,
    PageRequest,
    PageResponse,
    compute_page_meta,
)


def _sample_user(*, role: ActorRole = ActorRole.OPERATOR) -> CurrentUser:
    return CurrentUser(
        id=new_uuidv7(),
        user_key="EMP-001",
        display_name="김운영",
        actor_role=role,
        employee_id=new_uuidv7(),
        emp_code="EMP-001",
        employment_status=EmploymentStatus.ACTIVE,
    )


class TestApiContractValidationAndCursor:
    def test_request_and_response_base_class_hierarchy_and_cursor_override(self) -> None:
        assert issubclass(PageRequest, BaseRequest)
        assert issubclass(CursorPageRequest, BaseRequest)
        assert issubclass(PostListRequest, PageRequest)
        assert issubclass(SyncStatusRequest, PageRequest)
        assert issubclass(ChatHistoryCursorRequest, CursorPageRequest)
        assert issubclass(SearchRequest, BaseRequest)

        assert issubclass(ListResponse, BaseResponse)
        assert issubclass(PageResponse, ListResponse)
        assert issubclass(CursorPageResponse, ListResponse)
        assert issubclass(PostResponse, BaseResponse)
        assert issubclass(PostPageResponse, PageResponse)
        assert issubclass(PolicyResponse, BaseResponse)
        assert issubclass(PolicyPageResponse, PageResponse)
        assert issubclass(KnowledgeSyncStatusResponse, PageResponse)

        # 커서 부모(1..100, 기본 20) vs 이력 자식 오버라이드(1..500, 기본 100)
        assert CursorPageRequest().limit == 20
        assert ChatHistoryCursorRequest().limit == 100
        assert ChatHistoryCursorRequest(limit=300).limit == 300
        with pytest.raises(ValidationError):
            CursorPageRequest(limit=101)
        with pytest.raises(ValidationError):
            ChatHistoryCursorRequest(limit=501)

        # 쿼리 요청 모델도 BaseRequest 상속으로 오타 파라미터 및 NUL 차단 (필드 경로 보존)
        with pytest.raises(ValidationError):
            PostListRequest(limt=10)  # type: ignore[call-arg]
        with pytest.raises(ValidationError) as nul_exc:
            SearchRequest(query="검색\x00질의")
        assert nul_exc.value.errors()[0]["loc"] == ("query",)
        # cursor 필드는 400 invalid_cursor 일원화를 위해 BaseRequest NUL 검사에서 제외
        assert CursorPageRequest(cursor="a\x00b").cursor == "a\x00b"

    def test_all_http_request_and_response_dtos_inherit_base_classes(self) -> None:
        import importlib
        import inspect
        from pathlib import Path

        from pydantic import BaseModel

        repo_root = Path(__file__).resolve().parents[2]
        schema_modules = [
            "app.shared.contracts.retrieval",
            *(
                ".".join(path.relative_to(repo_root).with_suffix("").parts)
                for path in sorted((repo_root / "app").rglob("schemas.py"))
                if path.relative_to(repo_root).as_posix() != "app/shared/http/schemas.py"
            ),
        ]
        for mod_name in schema_modules:
            mod = importlib.import_module(mod_name)
            for cls_name, cls_obj in inspect.getmembers(mod, inspect.isclass):
                if cls_obj.__module__ != mod_name or not issubclass(cls_obj, BaseModel):
                    continue
                if cls_name.endswith("Request"):
                    assert issubclass(cls_obj, BaseRequest), f"{mod_name}.{cls_name} must inherit BaseRequest"
                elif cls_name.endswith("Response"):
                    assert issubclass(cls_obj, BaseResponse), f"{mod_name}.{cls_name} must inherit BaseResponse"

    def test_compute_page_meta_handles_empty_middle_last_and_out_of_range_pages(self) -> None:
        assert compute_page_meta(page=1, size=20, total_items=0) == (0, False, False)
        assert compute_page_meta(page=1, size=20, total_items=45) == (3, True, False)
        assert compute_page_meta(page=2, size=20, total_items=45) == (3, True, True)
        assert compute_page_meta(page=3, size=20, total_items=45) == (3, False, True)
        assert compute_page_meta(page=4, size=20, total_items=45) == (3, False, True)

    def test_request_dtos_forbid_extra_fields_nul_bytes_and_unsafe_doc_codes(self) -> None:
        with pytest.raises(ValidationError):
            PostCreateRequest(
                title="제목",
                content="본문",
                category="NOTICE",
                dept_code="OPS",
                unknown_field="x",  # type: ignore[call-arg]
            )

        with pytest.raises(ValidationError):
            PostCreateRequest(title="제목\x00악성", content="본문", category="NOTICE", dept_code="OPS")

        with pytest.raises(ValidationError):
            ChatStreamRequest(message="질문\x00포함")

        preserved = ChatStreamRequest(message="  코드 블록\n  들여쓰기 유지  ")
        assert preserved.message == "  코드 블록\n  들여쓰기 유지  "

        with pytest.raises(ValidationError):
            ChatResumeRequest(
                thread_id=new_uuidv7(),
                approval_id="apr-1",
                decision="approve",
                comment="승인\x00코멘트",
            )

        for bad_code in ("POL/2026/01", "../etc", "POL..1", "규정-01", "POL-1\n", "-POL"):
            with pytest.raises(ValidationError):
                PolicyCreateRequest(doc_code=bad_code, title="규정", content_md="# 내용")

        valid_policy = PolicyCreateRequest(
            doc_code="POL_2026.01-A",
            title="규정",
            content_md="# 내용",
            expected_version=0,
        )
        assert valid_policy.doc_code == "POL_2026.01-A"
        assert valid_policy.expected_version == 0

    def test_hmac_cursor_roundtrip_microsecond_precision_and_fail_closed_tamper_checks(self) -> None:
        signing_key = derive_cursor_signing_key(cursor_signing_secret="", internal_api_token="dev-internal-token")
        other_key = derive_cursor_signing_key(cursor_signing_secret="rotated-secret", internal_api_token="x")
        ts = datetime(2026, 12, 25, 17, 30, 12, 987654, tzinfo=UTC)
        row_id = new_uuidv7()

        token = encode_timestamp_uuid_cursor(
            endpoint="chat_threads",
            scope="user-a",
            ts=ts,
            row_id=row_id,
            signing_key=signing_key,
        )
        assert len(token) <= MAX_CURSOR_LENGTH
        decoded_ts, decoded_id = decode_timestamp_uuid_cursor(
            token,
            endpoint="chat_threads",
            scope="user-a",
            signing_key=signing_key,
        )
        assert decoded_ts == ts
        assert decoded_id == row_id

        # 다른 사용자 스코프·다른 엔드포인트·서명 키 불일치·빈 문자열·길이 초과·변조 모두 실패
        with pytest.raises(InvalidCursorError):
            decode_timestamp_uuid_cursor(token, endpoint="chat_threads", scope="user-b", signing_key=signing_key)
        with pytest.raises(InvalidCursorError):
            decode_timestamp_uuid_cursor(token, endpoint="chat_history", scope="user-a", signing_key=signing_key)
        with pytest.raises(InvalidCursorError):
            decode_timestamp_uuid_cursor(token, endpoint="chat_threads", scope="user-a", signing_key=other_key)
        for bad_cursor in ("", "   ", "a" * (MAX_CURSOR_LENGTH + 1), "not-a-cursor", f"{token}x", "한글.커서"):
            with pytest.raises(InvalidCursorError):
                decode_cursor(bad_cursor, endpoint="chat_threads", scope="user-a", signing_key=signing_key)

        nul_token = encode_cursor(
            endpoint="chat_threads",
            scope="user-a",
            keys=["abc\x00def"],
            signing_key=signing_key,
        )
        with pytest.raises(InvalidCursorError):
            decode_cursor(nul_token, endpoint="chat_threads", scope="user-a", signing_key=signing_key)


class TestProblemDetailsHeadersAndOpenApi:
    async def test_malformed_json_returns_400_and_validation_error_returns_422_with_errors_array(self) -> None:
        settings = OpsSettings(_env_file=None, app_env="local", mcp_enabled=False)
        app = create_app(settings=settings, open_db_pool=False, open_redis=False)
        app.dependency_overrides[get_current_user] = lambda: _sample_user()

        async with app.router.lifespan_context(app):
            app.state.runtime.ops_session_factory = object()
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                bad_json = await client.post(
                    "/api/v1/posts",
                    content="{broken json",
                    headers={"Content-Type": "application/json"},
                )
                assert bad_json.status_code == 400
                assert bad_json.headers["content-type"].startswith(PROBLEM_JSON_MEDIA_TYPE)
                assert bad_json.headers["cache-control"] == "private, no-store"
                assert "X-User-Id" in bad_json.headers.get("vary", "")
                bad_json_body = bad_json.json()
                assert bad_json_body["code"] == "bad_request"
                assert bad_json_body["trace_id"] == bad_json.headers["x-trace-id"]
                assert "errors" not in bad_json_body

                val_err = await client.post(
                    "/api/v1/posts",
                    json={"title": "   ", "content": "ok", "category": "NOTICE", "dept_code": "OPS", "extra": 1},
                )
                assert val_err.status_code == 422
                assert val_err.headers["content-type"].startswith(PROBLEM_JSON_MEDIA_TYPE)
                val_body = val_err.json()
                assert val_body["code"] == "validation_error"
                assert isinstance(val_body["errors"], list) and len(val_body["errors"]) >= 2
                for item in val_body["errors"]:
                    assert set(item.keys()) == {"field", "reason", "message"}
                    assert not item["message"].startswith("Value error, ")

                bad_path_code = await client.get("/api/v1/policies/POL..1")
                assert bad_path_code.status_code == 422
                assert bad_path_code.json()["code"] == "validation_error"

                typo_query = await client.get("/api/v1/posts", params={"limt": 10})
                assert typo_query.status_code == 422
                assert typo_query.json()["code"] == "validation_error"

    async def test_500_unexpected_error_preserves_request_trace_id_in_body_header_and_log(
        self,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        app = FastAPI()
        register_common_error_handlers(app, vary_header="X-User-Id")
        app.add_middleware(SecurityHeadersMiddleware, vary_header="X-User-Id")
        app.add_middleware(TraceIdMiddleware)

        @app.get("/api/v1/boom")
        async def boom() -> None:
            raise RuntimeError("boom")

        incoming_trace = "0123456789abcdef0123456789abcdef"
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        with caplog.at_level("ERROR"):
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                resp = await client.get("/api/v1/boom", headers={"X-Trace-Id": incoming_trace})

        assert resp.status_code == 500
        assert resp.headers["content-type"].startswith(PROBLEM_JSON_MEDIA_TYPE)
        assert resp.headers["x-trace-id"] == incoming_trace
        assert resp.headers["cache-control"] == "private, no-store"
        assert "X-User-Id" in resp.headers.get("vary", "")
        assert resp.json()["trace_id"] == incoming_trace
        assert any(getattr(rec, "trace_id", None) == incoming_trace for rec in caplog.records)

    async def test_401_includes_www_authenticate_for_ops_and_retrieval_services(self) -> None:
        ops_app = create_app(
            settings=OpsSettings(_env_file=None, app_env="local", default_user_id=""),
            open_db_pool=False,
            open_redis=False,
        )
        async with ops_app.router.lifespan_context(ops_app):
            ops_app.state.runtime.ops_session_factory = object()
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=ops_app), base_url="http://test") as client:
                ops_401 = await client.get("/api/v1/users/me")
        assert ops_401.status_code == 401
        assert ops_401.headers.get("www-authenticate") == 'X-User-Id realm="ops-flow"'

        ret_app = create_retrieval_app(
            settings=RetrievalSettings(_env_file=None, app_env="local", internal_api_token="secret-tok"),
            open_db_pool=False,
        )
        async with ret_app.router.lifespan_context(ret_app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=ret_app), base_url="http://test") as client:
                ret_401 = await client.get("/v1/sync-status")
        assert ret_401.status_code == 401
        assert ret_401.headers.get("www-authenticate") == "Bearer"
        assert ret_401.headers.get("cache-control") == "no-store"

    def test_openapi_registers_problem_details_and_removes_default_validation_schemas(self) -> None:
        for app in (
            create_app(settings=OpsSettings(_env_file=None, app_env="local"), open_db_pool=False, open_redis=False),
            create_retrieval_app(
                settings=RetrievalSettings(_env_file=None, app_env="local"),
                open_db_pool=False,
            ),
        ):
            schema: dict[str, Any] = app.openapi()
            schemas = schema["components"]["schemas"]
            assert "ProblemDetailResponse" in schemas
            assert "ValidationErrorItem" in schemas
            assert "HTTPValidationError" not in schemas
            assert "ValidationError" not in schemas

            for path_key, path_item in schema["paths"].items():
                for method_key, operation in path_item.items():
                    if not isinstance(operation, dict):
                        continue
                    for status_code, resp_obj in operation.get("responses", {}).items():
                        if path_key == "/ready" and method_key == "get" and status_code == "503":
                            assert PROBLEM_JSON_MEDIA_TYPE not in resp_obj.get("content", {})
                            continue
                        if str(status_code).startswith(("4", "5")):
                            content = resp_obj.get("content", {})
                            assert PROBLEM_JSON_MEDIA_TYPE in content

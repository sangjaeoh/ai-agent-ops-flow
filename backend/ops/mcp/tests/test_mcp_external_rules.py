from __future__ import annotations

import json
from datetime import date

import pytest

from ops_mcp.core.config import McpServerSettings, validate_mcp_settings
from ops_mcp.tools.external import (
    LOCAL_HOLIDAYS_PATH,
    PreparedWebhookRequest,
    calculate_workdays_summary,
    load_local_kr_holidays,
    parse_holiday_date_range,
    parse_nager_holidays_payload,
    prepare_webhook_request,
    resolve_holiday_source,
)


class TestMcpPackageDefaults:
    def test_ops_mcp_default_service_name_and_local_holidays_data_file(self) -> None:
        settings = McpServerSettings(_env_file=None)
        assert settings.service_name == "ops-mcp"
        assert LOCAL_HOLIDAYS_PATH.is_file()
        holidays = load_local_kr_holidays(LOCAL_HOLIDAYS_PATH)
        assert {2025, 2026, 2027}.issubset(holidays.keys())

    def test_validate_mcp_settings_allows_production_defaults_and_enforces_common_guards(self) -> None:
        # APP_ENV=production accepts default dev- token, default DSN, blank mock webhooks, and http:// webhooks
        validate_mcp_settings(
            McpServerSettings(
                _env_file=None,
                app_env="production",
                webhook_channels_json='{"general_affairs":"","ops_alert":"http://hooks.local:9000/ops"}',
            )
        )

        with pytest.raises(RuntimeError, match="MCP_API_TOKEN"):
            validate_mcp_settings(McpServerSettings(_env_file=None, app_env="production", mcp_api_token="   "))
        secret_like = "mcp-dsn-secret-check"
        for bad_dsn in (
            "",
            "   ",
            f"mysql://mcp_readonly:{secret_like}@postgres:3306/ops_flow",
            f"postgresql://mcp_readonly:{secret_like}@:5432/ops_flow",
            f"postgresql://mcp_readonly:{secret_like}@postgres:0/ops_flow",
            f"postgresql://mcp_readonly:{secret_like}@bad host:5432/ops_flow",
            f"postgresql://mcp_readonly:{secret_like}@postgres:5432/ops_flow\n",
            f" postgresql://mcp_readonly:{secret_like}@postgres:5432/ops_flow ",
            f"postgresql://mcp_readonly:{secret_like}@postgres:5432/ops_flow ",
            f"postgresql://mcp_readonly:{secret_like}@postgres:/ops_flow",
            f"postgresql://mcp_readonly:{secret_like}@[::1]:/ops_flow",
            f"POSTGRESQL://mcp_readonly:{secret_like}@postgres:5432/ops_flow",
            f"PostgreSQL+psycopg://mcp_readonly:{secret_like}@postgres:5432/ops_flow",
            f"postgresql://mcp_readonly:{secret_like}@extra:notaport@postgres:5432/ops_flow",
            f"postgresql://mcp_readonly:{secret_like}@postgres:5432#frag",
            f"postgresql://mcp_readonly:{secret_like}@postgres:5432#",
            f"postgresql://mcp_readonly:{secret_like}@postgres\\evil:5432/ops_flow",
            f"postgresql://mcp_readonly:{secret_like}@postgres\u200b:5432/ops_flow",
            f"postgresql://mcp_readonly:{secret_like}@postgres\x80:5432/ops_flow",
            f"postgresql://mcp_readonly:{secret_like}@[v1.a]:5432/ops_flow",
            f"postgresql://mcp_readonly:{secret_like}@192.168.1.300:5432/ops_flow",
            f"postgresql://mcp_readonly:{secret_like}@0177.0.0.1:5432/ops_flow",
        ):
            with pytest.raises(RuntimeError, match="MCP_READONLY_DB_DSN") as exc_info:
                validate_mcp_settings(
                    McpServerSettings(_env_file=None, app_env="production", mcp_readonly_db_dsn=bad_dsn)
                )
            assert secret_like not in str(exc_info.value)
        for bad_webhook in (
            "ftp://hooks.local/ops",
            "http://:9000/ops",
            "http://hooks.local:notaport/ops",
            "http://hooks.local:0/ops",
            "http://bad host:9000/ops",
            "http://hooks.local:/ops",
            "http://[::1]:/ops",
            "HTTP://hooks.local:9000/ops",
            "HTTPS://hooks.local/ops",
            "http://[v1.a]:9000/ops",
            "http://hooks.local\u200b/ops",
            "http://hooks.local\x80/ops",
            "http://hooks.local/ops#frag",
            "http://hooks.local/ops\ufeff",
            "http://evil.com\\@hooks.local/ops",
            "http://192.168.1.300:8000/ops",
            "http://0177.0.0.1:8000/ops",
        ):
            with pytest.raises(RuntimeError, match="webhook URL"):
                validate_mcp_settings(
                    McpServerSettings(
                        _env_file=None,
                        app_env="production",
                        webhook_channels_json=json.dumps({"ops_alert": bad_webhook}),
                    )
                )
        for bad_nager in (
            "ftp://bad.example",
            "http://:8080",
            "https://date.nager.at:notaport/api/v3",
            " https://date.nager.at/api/v3 ",
            "https://date.nager.at/api/v3 ",
            "https://date.nager.at:/api/v3",
            "https://[::1]:/api/v3",
            "HTTPS://date.nager.at/api/v3",
            "HTTP://date.nager.at/api/v3",
            "https://[v1.a]/api/v3",
            "https://date.nager.at\u200b/api/v3",
            "https://date.nager.at/api/v3\ufeff",
            "https://date.nager.at/api/v3#frag",
            "https://evil.com\\@date.nager.at/api/v3",
            "http://192.168.1.300:8000/api/v3",
            "http://0177.0.0.1:8000/api/v3",
        ):
            with pytest.raises(RuntimeError, match="NAGER_API_BASE_URL"):
                validate_mcp_settings(McpServerSettings(_env_file=None, nager_api_base_url=bad_nager))
        validate_mcp_settings(McpServerSettings(_env_file=None, nager_api_base_url="https://[::1]/api/v3"))
        with pytest.raises(RuntimeError, match="MCP_DB_POOL_SIZE"):
            validate_mcp_settings(McpServerSettings(_env_file=None, mcp_db_pool_size=0))
        with pytest.raises(RuntimeError, match="MCP_DB_MAX_OVERFLOW"):
            validate_mcp_settings(McpServerSettings(_env_file=None, mcp_db_max_overflow=-1))


class TestMcpHolidayPureRules:
    def test_parse_holiday_date_range_validates_iso_order_and_366_day_cap(self) -> None:
        assert parse_holiday_date_range(" 2026-05-01 ", "2026-05-01") == (
            date(2026, 5, 1),
            date(2026, 5, 1),
            1,
        )
        # Leap year full span (366 days inclusive) is allowed
        assert parse_holiday_date_range("2024-01-01", "2024-12-31") == (
            date(2024, 1, 1),
            date(2024, 12, 31),
            366,
        )

        # 367 days exceeds MAX_HOLIDAY_SPAN_DAYS
        with pytest.raises(ValueError, match="cannot exceed 366 days"):
            parse_holiday_date_range("2024-01-01", "2025-01-01")

        with pytest.raises(ValueError, match="on or before"):
            parse_holiday_date_range("2026-05-10", "2026-05-01")

        with pytest.raises(ValueError, match="YYYY-MM-DD"):
            parse_holiday_date_range("2026/05/01", "2026-05-02")

    def test_parse_nager_holidays_payload_normalizes_iso_dates_and_name_fallbacks(self) -> None:
        parsed = parse_nager_holidays_payload(
            [
                "skip-non-dict",
                {"date": "   ", "localName": "빈날짜"},
                {"date": "20260101", "localName": " 신정 ", "name": "New Year's Day"},
                {"date": "2026-03-01", "localName": "   ", "name": "Independence Movement Day"},
                {"date": "2026-05-05", "localName": "", "name": "  "},
            ]
        )
        assert parsed == {
            "2026-01-01": "신정",
            "2026-03-01": "Independence Movement Day",
            "2026-05-05": "공휴일",
        }

        with pytest.raises(ValueError, match="JSON array"):
            parse_nager_holidays_payload({"date": "2026-01-01"})

        with pytest.raises(ValueError):
            parse_nager_holidays_payload([{"date": "not-a-date", "localName": "오류"}])

    def test_resolve_holiday_source_and_calculate_workdays_summary_deduplicates_weekend_holidays(self) -> None:
        assert resolve_holiday_source(used_nager=True, used_fallback=False) == "nager_api"
        assert resolve_holiday_source(used_nager=False, used_fallback=True) == "local_fallback"
        assert resolve_holiday_source(used_nager=True, used_fallback=True) == "partial_fallback"

        # 2026-02-27 (Fri) .. 2026-03-02 (Mon): 4 days total
        # - 2026-02-28 (Sat): weekend
        # - 2026-03-01 (Sun): weekend AND holiday (must NOT be double-subtracted!)
        # - 2026-03-02 (Mon): substitute holiday (weekday holiday)
        # -> weekend_days=2, holidays=2, workdays=1 (only 2026-02-27)
        summary = calculate_workdays_summary(
            date(2026, 2, 27),
            date(2026, 3, 2),
            {
                "2026-03-01": "삼일절",
                "2026-03-02": "대체공휴일(삼일절)",
                "2026-05-05": "어린이날",
            },
            source="nager_api",
            verified_years=(2025, 2026, 2027),
        )
        assert summary == {
            "start_date": "2026-02-27",
            "end_date": "2026-03-02",
            "total_days": 4,
            "weekend_days": 2,
            "holidays": [
                {"date": "2026-03-01", "name": "삼일절"},
                {"date": "2026-03-02", "name": "대체공휴일(삼일절)"},
            ],
            "workdays": 1,
            "source": "nager_api",
            "warning": None,
        }

        partial_warning = calculate_workdays_summary(
            date(2027, 12, 31),
            date(2028, 1, 1),
            {"2028-01-01": "신정"},
            source="partial_fallback",
            verified_years=(2025, 2026, 2027),
            out_of_range_fallback_years=(2028,),
        )
        assert partial_warning["source"] == "partial_fallback"
        assert partial_warning["warning"] is not None
        assert "2025-2027" in partial_warning["warning"]
        assert "2028" in partial_warning["warning"]

        with pytest.raises(ValueError, match="on or before"):
            calculate_workdays_summary(
                date(2026, 3, 2),
                date(2026, 3, 1),
                {},
                source="nager_api",
                verified_years=(2026,),
            )


class TestMcpWebhookPureRules:
    def test_prepare_webhook_request_validates_allowlist_lengths_mock_mode_and_urls(self) -> None:
        channels = {
            "general_affairs": "",
            "ops_alert": " https://hooks.internal.example/ops ",
            "bad_scheme": "ftp://hooks.internal.example/ops",
            "no_host": "https:///only-path",
            "missing_host_port": "http://:9000/ops",
            "bad_port": "http://hooks.internal.example:notaport/ops",
            "empty_port": "http://hooks.internal.example:/ops",
            "ipv6_empty_port": "http://[::1]:/ops",
            "upper_scheme": "HTTP://hooks.internal.example/ops",
            "ipvfuture": "http://[v1.a]:9000/ops",
            "zero_width": "http://hooks.internal.example\u200b/ops",
            "fragment": "http://hooks.internal.example/ops#frag",
            "backslash": "http://evil.com\\@hooks.internal.example/ops",
            "bad_ipv4_overflow": "http://192.168.1.300:8000/ops",
            "bad_ipv4_octal": "http://0177.0.0.1:8000/ops",
        }

        mock_req = prepare_webhook_request(
            channel_key=" general_affairs ",
            title="  비품 요청  ",
            message="  모니터 암 신청  ",
            idempotency_key="  t1:abc  ",
            webhook_channels=channels,
            trace_id="trace-1",
        )
        assert mock_req == PreparedWebhookRequest(
            channel_key="general_affairs",
            title="비품 요청",
            message="모니터 암 신청",
            idempotency_key="t1:abc",
            target_url=None,
            headers={},
            body={},
        )

        live_req = prepare_webhook_request(
            channel_key="ops_alert",
            title="장애 알림",
            message="복구 확인 요청",
            idempotency_key="t2:def",
            webhook_channels=channels,
            trace_id="  trace-xyz  ",
        )
        assert live_req.target_url == "https://hooks.internal.example/ops"
        assert live_req.headers == {
            "Content-Type": "application/json",
            "X-Idempotency-Key": "t2:def",
            "X-Trace-Id": "trace-xyz",
        }
        assert live_req.body == {
            "channel_key": "ops_alert",
            "title": "장애 알림",
            "message": "복구 확인 요청",
        }

        # Blank trace_id must NOT propagate an empty X-Trace-Id header
        blank_trace_req = prepare_webhook_request(
            channel_key="ops_alert",
            title="제목",
            message="본문",
            idempotency_key="t3:ghi",
            webhook_channels=channels,
            trace_id="   ",
        )
        assert "X-Trace-Id" not in blank_trace_req.headers

        with pytest.raises(ValueError, match="not allowed"):
            prepare_webhook_request(
                channel_key="unknown_team",
                title="제목",
                message="본문",
                idempotency_key="k",
                webhook_channels=channels,
            )

        for bad_kwargs, match_text in (
            ({"title": "   ", "message": "본문", "idempotency_key": "k"}, "title"),
            ({"title": "T" * 101, "message": "본문", "idempotency_key": "k"}, "title"),
            ({"title": "제목", "message": "   ", "idempotency_key": "k"}, "message"),
            ({"title": "제목", "message": "M" * 1001, "idempotency_key": "k"}, "message"),
            ({"title": "제목", "message": "본문", "idempotency_key": "   "}, "idempotency_key"),
        ):
            with pytest.raises(ValueError, match=match_text):
                prepare_webhook_request(
                    channel_key="general_affairs",
                    webhook_channels=channels,
                    **bad_kwargs,
                )

        for bad_channel in (
            "bad_scheme",
            "no_host",
            "missing_host_port",
            "bad_port",
            "empty_port",
            "ipv6_empty_port",
            "upper_scheme",
            "ipvfuture",
            "zero_width",
            "fragment",
            "backslash",
            "bad_ipv4_overflow",
            "bad_ipv4_octal",
        ):
            with pytest.raises(ValueError, match="invalid"):
                prepare_webhook_request(
                    channel_key=bad_channel,
                    title="제목",
                    message="본문",
                    idempotency_key="k",
                    webhook_channels=channels,
                )

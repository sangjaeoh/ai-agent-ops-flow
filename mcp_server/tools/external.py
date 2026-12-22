from __future__ import annotations

import json
import logging
from collections.abc import Collection
from datetime import date, timedelta
from functools import lru_cache
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx

logger = logging.getLogger(__name__)

DEFAULT_NAGER_BASE_URL = "https://date.nager.at/api/v3"
LOCAL_HOLIDAYS_PATH = Path(__file__).resolve().parents[1] / "data" / "kr_holidays_2025_2027.json"
MAX_HOLIDAY_SPAN_DAYS = 366


def format_verified_years_span(years: Collection[int]) -> str:
    """로컬 공휴일 테이블이 포함하는 연도 집합을 `YYYY-YYYY` 형식으로 요약한다."""
    if not years:
        return "none"
    min_year = min(years)
    max_year = max(years)
    return f"{min_year}" if min_year == max_year else f"{min_year}-{max_year}"


@lru_cache(maxsize=4)
def load_local_kr_holidays(path: Path = LOCAL_HOLIDAYS_PATH) -> dict[int, dict[str, str]]:
    """내장 또는 지정된 한국 공휴일 테이블 JSON(대체공휴일 포함)을 로드한다."""
    resolved = path.resolve()
    raw = json.loads(resolved.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("Local holidays JSON must be a mapping of year string to holiday list.")
    parsed: dict[int, dict[str, str]] = {}
    for year_str, entries in raw.items():
        year_int = int(year_str)
        parsed[year_int] = {str(item["date"]): str(item["name"]) for item in entries}
    return parsed


def parse_webhook_channels(raw_json: str) -> dict[str, str]:
    """WEBHOOK_CHANNELS_JSON을 검증된 `channel_key -> URL` 허용 목록 맵으로 파싱한다."""
    if not raw_json or not raw_json.strip():
        return {"general_affairs": "", "ops_alert": ""}
    try:
        loaded = json.loads(raw_json)
    except ValueError as exc:
        raise ValueError(f"WEBHOOK_CHANNELS_JSON is not valid JSON: {exc}") from exc
    if not isinstance(loaded, dict):
        raise ValueError("WEBHOOK_CHANNELS_JSON must be a JSON object mapping channel_key to URL.")

    channels: dict[str, str] = {}
    for key, value in loaded.items():
        if not isinstance(key, str) or not key.strip():
            raise ValueError("Webhook channel_key must be a non-empty string.")
        if value is None:
            channels[key.strip()] = ""
        elif isinstance(value, str):
            channels[key.strip()] = value.strip()
        else:
            raise ValueError(f"Webhook URL for channel '{key}' must be a string.")
    return channels


async def _fetch_year_holidays_from_nager(
    year: int,
    *,
    base_url: str = DEFAULT_NAGER_BASE_URL,
    http_client: httpx.AsyncClient | None = None,
    trace_id: str | None = None,
) -> dict[str, str]:
    url = f"{base_url.rstrip('/')}/PublicHolidays/{year}/KR"
    headers: dict[str, str] = {"Accept": "application/json"}
    if trace_id:
        headers["X-Trace-Id"] = trace_id

    timeout = httpx.Timeout(3.0)
    if http_client is not None:
        response = await http_client.get(url, headers=headers, timeout=timeout, follow_redirects=False)
    else:
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=False) as client:
            response = await client.get(url, headers=headers)

    if response.status_code != 200:
        raise httpx.HTTPStatusError(
            f"Nager.Date returned HTTP {response.status_code}",
            request=response.request,
            response=response,
        )

    payload = response.json()
    if not isinstance(payload, list):
        raise ValueError("Nager.Date response payload must be a JSON array.")

    result: dict[str, str] = {}
    for entry in payload:
        if not isinstance(entry, dict):
            continue
        date_str = str(entry.get("date", "")).strip()
        if not date_str:
            continue
        # ISO 날짜 형식 검증
        date.fromisoformat(date_str)
        name = str(entry.get("localName") or entry.get("name") or "공휴일").strip()
        result[date_str] = name
    return result


async def get_kr_holidays_and_workdays_impl(
    *,
    start_date: str,
    end_date: str,
    nager_base_url: str = DEFAULT_NAGER_BASE_URL,
    local_holidays_path: Path | None = None,
    http_client: httpx.AsyncClient | None = None,
    trace_id: str | None = None,
) -> dict[str, Any]:
    """3초 타임아웃의 Nager.Date 조회와 로컬 폴백으로 기간 내 한국 공휴일·영업일을 계산한다."""
    try:
        start = date.fromisoformat(start_date.strip())
        end = date.fromisoformat(end_date.strip())
    except ValueError as exc:
        raise ValueError("start_date and end_date must use YYYY-MM-DD format.") from exc

    if start > end:
        raise ValueError("start_date must be on or before end_date.")

    total_days = (end - start).days + 1
    if total_days > MAX_HOLIDAY_SPAN_DAYS:
        raise ValueError(f"Date range cannot exceed {MAX_HOLIDAY_SPAN_DAYS} days.")

    local_table = load_local_kr_holidays(local_holidays_path or LOCAL_HOLIDAYS_PATH)
    verified_years = frozenset(local_table.keys())
    holiday_map: dict[str, str] = {}
    used_nager = False
    used_fallback = False
    out_of_range_fallback_years: list[int] = []

    for year in range(start.year, end.year + 1):
        try:
            year_holidays = await _fetch_year_holidays_from_nager(
                year,
                base_url=nager_base_url,
                http_client=http_client,
                trace_id=trace_id,
            )
            used_nager = True
            holiday_map.update(year_holidays)
        except (httpx.HTTPError, ValueError, OSError) as exc:
            logger.warning(
                "Nager.Date 공휴일 조회 실패 (year=%d); 로컬 한국 공휴일 테이블로 폴백: %s",
                year,
                exc,
                extra={"event": "holiday_api_fallback", "year": year},
            )
            used_fallback = True
            if year not in verified_years:
                out_of_range_fallback_years.append(year)
            holiday_map.update(local_table.get(year, {}))

    if used_nager and used_fallback:
        source = "partial_fallback"
    elif used_fallback:
        source = "local_fallback"
    else:
        source = "nager_api"

    holidays_in_range: list[dict[str, str]] = []
    weekend_days = 0
    workdays = 0
    cursor = start
    while cursor <= end:
        iso = cursor.isoformat()
        is_weekend = cursor.weekday() >= 5
        is_holiday = iso in holiday_map
        if is_weekend:
            weekend_days += 1
        if is_holiday:
            holidays_in_range.append({"date": iso, "name": holiday_map[iso]})
        if not is_weekend and not is_holiday:
            workdays += 1
        cursor += timedelta(days=1)

    warning: str | None = None
    if out_of_range_fallback_years:
        years_text = ", ".join(str(y) for y in out_of_range_fallback_years)
        verified_span = format_verified_years_span(verified_years)
        warning = (
            f"Years outside local verified range {verified_span} ({years_text}) "
            "may have unverified public or substitute holidays."
        )

    return {
        "start_date": start.isoformat(),
        "end_date": end.isoformat(),
        "total_days": total_days,
        "weekend_days": weekend_days,
        "holidays": holidays_in_range,
        "workdays": workdays,
        "source": source,
        "warning": warning,
    }


def _build_webhook_failure(
    *,
    channel_key: str,
    idempotency_key: str,
    detail: str,
    http_status: int | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "status": "failed",
        "error_code": "FAILED_NO_RETRY",
        "channel_key": channel_key,
        "idempotency_key": idempotency_key,
    }
    if http_status is not None:
        payload["http_status"] = http_status
    payload["detail"] = detail
    return payload


async def _post_webhook_json(
    *,
    url: str,
    body: dict[str, Any],
    headers: dict[str, str],
    http_client: httpx.AsyncClient | None,
) -> httpx.Response:
    timeout = httpx.Timeout(5.0)
    if http_client is not None:
        return await http_client.post(
            url,
            json=body,
            headers=headers,
            timeout=timeout,
            follow_redirects=False,
        )
    async with httpx.AsyncClient(timeout=timeout, follow_redirects=False) as client:
        return await client.post(url, json=body, headers=headers)


async def send_team_webhook_impl(
    *,
    channel_key: str,
    title: str,
    message: str,
    idempotency_key: str,
    webhook_channels: dict[str, str],
    http_client: httpx.AsyncClient | None = None,
    trace_id: str | None = None,
) -> dict[str, Any]:
    """허용 목록 채널로 `follow_redirects=False`, 5초 타임아웃, X-Idempotency-Key 헤더를 적용해 Webhook을 전송한다."""
    key = channel_key.strip()
    if key not in webhook_channels:
        raise ValueError(
            f"Channel '{channel_key}' is not allowed. Permitted channels: {sorted(webhook_channels.keys())}"
        )

    clean_title = title.strip()
    clean_message = message.strip()
    clean_idem = idempotency_key.strip()
    if not clean_title or len(clean_title) > 100:
        raise ValueError("title must be between 1 and 100 characters.")
    if not clean_message or len(clean_message) > 1000:
        raise ValueError("message must be between 1 and 1000 characters.")
    if not clean_idem:
        raise ValueError("idempotency_key must not be blank.")

    target_url = (webhook_channels[key] or "").strip()
    if not target_url:
        logger.info(
            "Webhook 채널 '%s'에 URL이 설정되지 않아 mock 모드로 실행함",
            key,
            extra={
                "event": "webhook_mock_sent",
                "channel_key": key,
                "idempotency_key": clean_idem,
            },
        )
        return {
            "status": "mock_sent",
            "channel_key": key,
            "title": clean_title,
            "message": clean_message,
            "idempotency_key": clean_idem,
        }

    parsed_url = urlparse(target_url)
    if parsed_url.scheme not in ("http", "https") or not parsed_url.netloc:
        raise ValueError(f"Configured webhook URL for channel '{key}' is invalid.")

    headers: dict[str, str] = {
        "Content-Type": "application/json",
        "X-Idempotency-Key": clean_idem,
    }
    if trace_id:
        headers["X-Trace-Id"] = trace_id

    body = {
        "channel_key": key,
        "title": clean_title,
        "message": clean_message,
    }

    try:
        response = await _post_webhook_json(
            url=target_url,
            body=body,
            headers=headers,
            http_client=http_client,
        )
    except httpx.HTTPError as exc:
        logger.warning(
            "Webhook 전송 실패 (channel='%s'): %s",
            key,
            exc,
            extra={
                "event": "webhook_delivery_failed",
                "channel_key": key,
                "idempotency_key": clean_idem,
            },
        )
        return _build_webhook_failure(
            channel_key=key,
            idempotency_key=clean_idem,
            detail=f"Webhook transport error: {type(exc).__name__}",
        )

    if 300 <= response.status_code < 400:
        logger.warning(
            "Webhook 리다이렉트 차단 (HTTP %d, channel='%s')",
            response.status_code,
            key,
            extra={
                "event": "webhook_redirect_blocked",
                "channel_key": key,
                "idempotency_key": clean_idem,
            },
        )
        return _build_webhook_failure(
            channel_key=key,
            idempotency_key=clean_idem,
            http_status=response.status_code,
            detail="Webhook redirect responses are forbidden.",
        )

    if response.status_code < 200 or response.status_code >= 300:
        logger.warning(
            "Webhook HTTP 오류 응답 (HTTP %d, channel='%s')",
            response.status_code,
            key,
            extra={
                "event": "webhook_http_error",
                "channel_key": key,
                "idempotency_key": clean_idem,
            },
        )
        return _build_webhook_failure(
            channel_key=key,
            idempotency_key=clean_idem,
            http_status=response.status_code,
            detail=f"Webhook endpoint returned HTTP {response.status_code}.",
        )

    logger.info(
        "Webhook 전송 완료 (channel='%s', HTTP %d)",
        key,
        response.status_code,
        extra={
            "event": "webhook_sent",
            "channel_key": key,
            "idempotency_key": clean_idem,
        },
    )
    return {
        "status": "sent",
        "channel_key": key,
        "title": clean_title,
        "idempotency_key": clean_idem,
        "http_status": response.status_code,
    }

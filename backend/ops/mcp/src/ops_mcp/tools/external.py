from __future__ import annotations

import ipaddress
import json
import logging
import re
import unicodedata
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlparse

import httpx

logger = logging.getLogger(__name__)

DEFAULT_NAGER_BASE_URL = "https://date.nager.at/api/v3"
_HOLIDAYS_FILENAME = "kr_holidays_2025_2027.json"
_IPV4_STYLE_HOST_RE = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$")


def _resolve_default_holidays_path() -> Path:
    resolved = Path(__file__).resolve()
    if len(resolved.parents) > 3:
        repo_candidate = resolved.parents[3] / "data" / _HOLIDAYS_FILENAME
        if repo_candidate.is_file():
            return repo_candidate
    cwd_candidate = Path.cwd() / "data" / _HOLIDAYS_FILENAME
    if cwd_candidate.is_file():
        return cwd_candidate
    return Path("/app/data") / _HOLIDAYS_FILENAME


LOCAL_HOLIDAYS_PATH = _resolve_default_holidays_path()
MAX_HOLIDAY_SPAN_DAYS = 366


def format_verified_years_span(years: Collection[int]) -> str:
    if not years:
        return "none"
    min_year = min(years)
    max_year = max(years)
    return f"{min_year}" if min_year == max_year else f"{min_year}-{max_year}"


@lru_cache(maxsize=4)
def load_local_kr_holidays(path: Path = LOCAL_HOLIDAYS_PATH) -> dict[int, dict[str, str]]:
    resolved = path.resolve()
    raw = json.loads(resolved.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("Local holidays JSON must be a mapping of year string to holiday list.")
    parsed: dict[int, dict[str, str]] = {}
    for year_str, entries in raw.items():
        year_int = int(year_str)
        parsed[year_int] = {str(item["date"]): str(item["name"]) for item in entries}
    return parsed


def _is_valid_ip_literal(hostport: str, hostname: str) -> bool:
    if hostport.startswith("["):
        try:
            ipaddress.IPv6Address(hostname)
        except ValueError:
            return False
    elif _IPV4_STYLE_HOST_RE.match(hostname):
        try:
            ipaddress.IPv4Address(hostname)
        except ValueError:
            return False
    return True


def is_valid_url(raw: str, *, allowed_schemes: Collection[str]) -> bool:
    if not raw or "#" in raw or any(ch.isspace() or unicodedata.category(ch) in ("Cc", "Cf") for ch in raw):
        return False
    try:
        parsed = urlparse(raw)
        hostname = parsed.hostname
        port = parsed.port
    except ValueError:
        return False
    if parsed.scheme not in allowed_schemes or not raw.startswith(f"{parsed.scheme}://") or not hostname:
        return False
    if parsed.netloc.count("@") > 1 or "\\" in parsed.netloc:
        return False
    hostport = parsed.netloc.rpartition("@")[2]
    if hostport.endswith(":") or not _is_valid_ip_literal(hostport, hostname):
        return False
    return port is None or 1 <= port <= 65535


def parse_webhook_channels(raw_json: str) -> dict[str, str]:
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


HolidaySource = Literal["nager_api", "local_fallback", "partial_fallback"]


@dataclass(frozen=True, slots=True)
class PreparedWebhookRequest:
    channel_key: str
    title: str
    message: str
    idempotency_key: str
    target_url: str | None
    headers: dict[str, str]
    body: dict[str, Any]


def parse_holiday_date_range(
    start_date: str,
    end_date: str,
    *,
    max_span_days: int = MAX_HOLIDAY_SPAN_DAYS,
) -> tuple[date, date, int]:
    try:
        start = date.fromisoformat(start_date.strip())
        end = date.fromisoformat(end_date.strip())
    except ValueError as exc:
        raise ValueError("start_date and end_date must use YYYY-MM-DD format.") from exc

    if start > end:
        raise ValueError("start_date must be on or before end_date.")

    total_days = (end - start).days + 1
    if total_days > max_span_days:
        raise ValueError(f"Date range cannot exceed {max_span_days} days.")
    return start, end, total_days


def parse_nager_holidays_payload(payload: Any) -> dict[str, str]:
    if not isinstance(payload, list):
        raise ValueError("Nager.Date response payload must be a JSON array.")

    result: dict[str, str] = {}
    for entry in payload:
        if not isinstance(entry, dict):
            continue
        date_str = str(entry.get("date", "")).strip()
        if not date_str:
            continue
        normalized_date = date.fromisoformat(date_str).isoformat()
        local_name = str(entry.get("localName") or "").strip()
        fallback_name = str(entry.get("name") or "").strip()
        result[normalized_date] = local_name or fallback_name or "공휴일"
    return result


def resolve_holiday_source(*, used_nager: bool, used_fallback: bool) -> HolidaySource:
    if used_nager and used_fallback:
        return "partial_fallback"
    if used_fallback:
        return "local_fallback"
    return "nager_api"


def calculate_workdays_summary(
    start: date,
    end: date,
    holiday_map: Mapping[str, str],
    *,
    source: HolidaySource,
    verified_years: Collection[int],
    out_of_range_fallback_years: Sequence[int] = (),
) -> dict[str, Any]:
    if start > end:
        raise ValueError("start_date must be on or before end_date.")

    total_days = (end - start).days + 1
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


def prepare_webhook_request(
    *,
    channel_key: str,
    title: str,
    message: str,
    idempotency_key: str,
    webhook_channels: Mapping[str, str],
    trace_id: str | None = None,
) -> PreparedWebhookRequest:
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
        return PreparedWebhookRequest(
            channel_key=key,
            title=clean_title,
            message=clean_message,
            idempotency_key=clean_idem,
            target_url=None,
            headers={},
            body={},
        )

    if not is_valid_url(target_url, allowed_schemes=("http", "https")):
        raise ValueError(f"Configured webhook URL for channel '{key}' is invalid.")

    headers: dict[str, str] = {
        "Content-Type": "application/json",
        "X-Idempotency-Key": clean_idem,
    }
    clean_trace_id = (trace_id or "").strip()
    if clean_trace_id:
        headers["X-Trace-Id"] = clean_trace_id

    body: dict[str, Any] = {
        "channel_key": key,
        "title": clean_title,
        "message": clean_message,
    }
    return PreparedWebhookRequest(
        channel_key=key,
        title=clean_title,
        message=clean_message,
        idempotency_key=clean_idem,
        target_url=target_url,
        headers=headers,
        body=body,
    )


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

    return parse_nager_holidays_payload(response.json())


async def get_kr_holidays_and_workdays_impl(
    *,
    start_date: str,
    end_date: str,
    nager_base_url: str = DEFAULT_NAGER_BASE_URL,
    local_holidays_path: Path | None = None,
    http_client: httpx.AsyncClient | None = None,
    trace_id: str | None = None,
) -> dict[str, Any]:
    start, end, _total_days = parse_holiday_date_range(start_date, end_date)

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
        except (httpx.HTTPError, httpx.InvalidURL, ValueError, OSError) as exc:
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

    return calculate_workdays_summary(
        start,
        end,
        holiday_map,
        source=resolve_holiday_source(used_nager=used_nager, used_fallback=used_fallback),
        verified_years=verified_years,
        out_of_range_fallback_years=out_of_range_fallback_years,
    )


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
    prepared = prepare_webhook_request(
        channel_key=channel_key,
        title=title,
        message=message,
        idempotency_key=idempotency_key,
        webhook_channels=webhook_channels,
        trace_id=trace_id,
    )
    if prepared.target_url is None:
        logger.info(
            "Webhook 채널 '%s'에 URL이 설정되지 않아 mock 모드로 실행함",
            prepared.channel_key,
            extra={
                "event": "webhook_mock_sent",
                "channel_key": prepared.channel_key,
                "idempotency_key": prepared.idempotency_key,
            },
        )
        return {
            "status": "mock_sent",
            "channel_key": prepared.channel_key,
            "title": prepared.title,
            "message": prepared.message,
            "idempotency_key": prepared.idempotency_key,
        }

    try:
        response = await _post_webhook_json(
            url=prepared.target_url,
            body=prepared.body,
            headers=prepared.headers,
            http_client=http_client,
        )
    except (httpx.HTTPError, httpx.InvalidURL) as exc:
        logger.warning(
            "Webhook 전송 실패 (channel='%s'): %s",
            prepared.channel_key,
            exc,
            extra={
                "event": "webhook_delivery_failed",
                "channel_key": prepared.channel_key,
                "idempotency_key": prepared.idempotency_key,
            },
        )
        return _build_webhook_failure(
            channel_key=prepared.channel_key,
            idempotency_key=prepared.idempotency_key,
            detail=f"Webhook transport error: {type(exc).__name__}",
        )

    if 300 <= response.status_code < 400:
        logger.warning(
            "Webhook 리다이렉트 차단 (HTTP %d, channel='%s')",
            response.status_code,
            prepared.channel_key,
            extra={
                "event": "webhook_redirect_blocked",
                "channel_key": prepared.channel_key,
                "idempotency_key": prepared.idempotency_key,
            },
        )
        return _build_webhook_failure(
            channel_key=prepared.channel_key,
            idempotency_key=prepared.idempotency_key,
            http_status=response.status_code,
            detail="Webhook redirect responses are forbidden.",
        )

    if response.status_code < 200 or response.status_code >= 300:
        logger.warning(
            "Webhook HTTP 오류 응답 (HTTP %d, channel='%s')",
            response.status_code,
            prepared.channel_key,
            extra={
                "event": "webhook_http_error",
                "channel_key": prepared.channel_key,
                "idempotency_key": prepared.idempotency_key,
            },
        )
        return _build_webhook_failure(
            channel_key=prepared.channel_key,
            idempotency_key=prepared.idempotency_key,
            http_status=response.status_code,
            detail=f"Webhook endpoint returned HTTP {response.status_code}.",
        )

    logger.info(
        "Webhook 전송 완료 (channel='%s', HTTP %d)",
        prepared.channel_key,
        response.status_code,
        extra={
            "event": "webhook_sent",
            "channel_key": prepared.channel_key,
            "idempotency_key": prepared.idempotency_key,
        },
    )
    return {
        "status": "sent",
        "channel_key": prepared.channel_key,
        "title": prepared.title,
        "idempotency_key": prepared.idempotency_key,
        "http_status": response.status_code,
    }

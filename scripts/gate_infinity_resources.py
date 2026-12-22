from __future__ import annotations

import argparse
import asyncio
import json
import logging
import math
import os
import platform
import re
import subprocess
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

from scripts._common import ROOT_DIR, ensure_root_on_sys_path, rewrite_docker_host_url

ensure_root_on_sys_path()

from app.shared.config import BaseServiceSettings
from app.shared.ml_client import (
    DEFAULT_EMBED_ALIAS,
    DEFAULT_EMBED_BATCH_SIZE,
    DEFAULT_RERANK_ALIAS,
    EMBEDDING_DIMENSION,
    LiteLLMEmbeddings,
    LiteLLMReranker,
)

INFINITY_RAM_LIMIT_GIB = 4.0
FULL_STACK_RAM_LIMIT_GIB = 6.5
WARM_STARTUP_LIMIT_SEC = 60.0
RERANK_P95_LIMIT_SEC = 2.0

EXPECTED_TOP2_IDS: frozenset[str] = frozenset(
    {
        "policy:POL-EXPENSE:v1#c3",
        "post:seed_dec_dinner:v1#c0",
    }
)

FULL_STACK_SERVICES: tuple[str, ...] = (
    "postgres",
    "redis",
    "rabbitmq",
    "litellm",
    "infinity",
    "api",
    "outbox-relay",
    "rag-worker",
    "retrieval-service",
    "mcp-server",
)

SCENARIO2_QUERY = "사내 규정 제4조 2항 경비 한도랑 방금 총무팀이 공지 게시판에 올린 12월 회식 예외 안내 알려줘."

# 500자 규정·게시글 청크를 모사한 12건의 벤치마크 후보 문서 풀
BENCHMARK_CANDIDATES: list[tuple[str, str]] = [
    (
        "policy:POL-EXPENSE:v1#c3",
        (
            "## 제4조 (식비 및 회식비 지원)\n"
            "1항: 야근 식대는 평일 20시 이후 근무 시 1인당 최대 18,000원까지 지원하며, 주류 결제는 식대 정산 대상에서 제외합니다.\n"
            "2항: 팀 회식비는 1인당 월 50,000원 한도 내에서 실비 지원하며, 참석 인원 명단과 법인카드 전표를 정산 시 반드시 첨부해야 합니다.\n"
            "3항: 연말 또는 전사 행사 등 총무팀이 별도 공지한 예외 기간에는 공지된 특별 한도를 우선 적용합니다."
        ),
    ),
    (
        "post:seed_dec_dinner:v1#c0",
        (
            "12월 연말 회식비 예외 안내\n[총무팀/NOTICE]\n"
            "12월 한 달간 연말 팀 회식 격려를 위해 POL-EXPENSE 제4조 2항의 기본 한도(1인당 월 50,000원)를 "
            "1인당 80,000원으로 한시 상향합니다. 팀별 1회 한정 적용되며 12월 26일까지 법인카드 전표와 참석자 명단을 제출해 주세요."
        ),
    ),
    (
        "post:seed_expense_cutoff:v1#c0",
        (
            "12월 법인카드 경비 정산 조기 마감 안내\n[총무팀/NOTICE]\n"
            "연말 결산 일정으로 인해 12월 집행 경비는 12월 30일 17:00까지 조기 마감합니다. "
            "기한 이후 제출 건은 익년 예산으로 이월 처리되므로 유의해 주세요."
        ),
    ),
    (
        "policy:POL-EXPENSE:v1#c1",
        (
            "## 제2조 (정산 기한 및 승인 권한)\n"
            "1항: 당월 집행된 경비는 익월 5영업일 이내에 경비 정산 시스템에 제출해야 합니다.\n"
            "2항: 건당 200,000원 미만 경비는 팀장 승인, 200,000원 이상 경비는 본부장 및 총무팀 합동 승인이 필요합니다."
        ),
    ),
    (
        "policy:POL-EXPENSE:v1#c2",
        (
            "## 제3조 (교통비 및 출장비)\n"
            "1항: 평일 22시 이후 야근 귀가 택시비는 실비 전액 지원하며, 출발지·도착지·결제 시각이 확인되는 영수증을 제출합니다.\n"
            "2항: 국내 지방 출장 시 숙박비는 1박당 최대 150,000원, 식비는 1일 40,000원 한도 내에서 실비 정산합니다."
        ),
    ),
    (
        "policy:POL-LEAVE:v1#c1",
        (
            "## 제2조 (연차 부여 및 차감 원칙)\n"
            "1항: 연차유급휴가는 근로기준법에 따라 매년 1월 1일 기준으로 부여되며, 반차(0.5일) 단위로 분할 사용할 수 있습니다.\n"
            "2항: 연속 휴가 기간 중 토요일, 일요일 및 법정 공휴일(대체공휴일 포함)은 연차 차감 일수에서 제외합니다."
        ),
    ),
    (
        "post:seed_vpn_maintenance:v1#c0",
        (
            "사내 VPN 게이트웨이 정기 점검 안내\n[인프라팀/OPS]\n"
            "12월 20일(일) 02:00~04:00 사내 VPN 게이트웨이 보안 패치가 진행됩니다. "
            "작업 중 최대 15분간 원격 접속이 끊길 수 있으니 배치 작업 일정을 조정해 주세요."
        ),
    ),
    (
        "post:seed_office_access_card:v1#c0",
        (
            "사원증 분실 시 재발급 및 임시 출입증 신청 방법\n[총무팀/QNA]\n"
            "사원증을 분실한 경우 즉시 총무팀 데스크에 분실 신고를 접수해 기존 카드를 정지하고, "
            "1층 안내데스크에서 임시 출입증을 발급받으실 수 있습니다. 재발급은 영업일 기준 2일 소요됩니다."
        ),
    ),
    (
        "post:seed_laptop_replacement:v1#c0",
        (
            "노트북 3년 주기 교체 신청 절차 Q&A\n[인프라팀/QNA]\n"
            "지급일로부터 36개월이 경과한 업무용 노트북은 분기 초 IT 헬프데스크 티켓으로 교체 신청할 수 있습니다. "
            "개발 직군은 RAM 32GB 이상 사양을 기본 제공합니다."
        ),
    ),
    (
        "post:seed_health_checkup:v1#c0",
        (
            "2026년 임직원 종합건강검진 미수검자 안내\n[HR팀/NOTICE]\n"
            "올해 종합건강검진 미수검자는 12월 18일까지 제휴 병원에서 예약을 완료해 주세요. "
            "검진 당일은 유급 공가(1일)가 부여되며 연차에서 차감되지 않습니다."
        ),
    ),
    (
        "post:seed_meeting_room_booking:v1#c0",
        (
            "대회의실 예약 노쇼 자동 취소 정책 안내\n[총무팀/OPS]\n"
            "회의실 예약 시작 시각 기준 15분 이내 체크인하지 않으면 예약이 자동 해제됩니다. "
            "외부 미팅이나 전사 행사는 예약 제목에 [외부] 말머리를 표기해 주세요."
        ),
    ),
    (
        "policy:POL-SECURITY:v1#c2",
        (
            "## 제3조 (외부 Webhook 및 알림 발송 통제)\n"
            "1항: 사내 시스템에서 외부 채널로 알림(Webhook)을 발송할 때는 보안팀과 총무팀이 사전 등록한 허용 채널만 사용할 수 있습니다.\n"
            "2항: 임의의 외부 URL 호출은 SSRF 방지를 위해 원천 차단하며, 알림 발송 전 명시적 승인(HITL)을 거쳐야 합니다."
        ),
    ),
]

_MEM_TOKEN_RE = re.compile(r"^\s*([0-9]+(?:\.[0-9]+)?)\s*([A-Za-z]+)\s*$")
_UNIT_MULTIPLIERS: dict[str, float] = {
    "b": 1.0,
    "kb": 1000.0,
    "mb": 1000.0**2,
    "gb": 1000.0**3,
    "tb": 1000.0**4,
    "kib": 1024.0,
    "mib": 1024.0**2,
    "gib": 1024.0**3,
    "tib": 1024.0**4,
}


class GateSettings(BaseServiceSettings):
    litellm_ml_base_url: str = "http://localhost:4000"
    litellm_master_key: str = "dev-litellm-master-key"
    embed_alias: str = DEFAULT_EMBED_ALIAS
    rerank_alias: str = DEFAULT_RERANK_ALIAS
    embed_batch_size: int = DEFAULT_EMBED_BATCH_SIZE
    rerank_top_k: int = 12


def percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = max(0, min(len(ordered) - 1, math.ceil((pct / 100.0) * len(ordered)) - 1))
    return ordered[idx]


def parse_docker_mem_bytes(usage_str: str) -> int:
    """`docker stats`의 MemUsage 문자열(예: `2.14GiB / 4GiB`)에서 사용량 바이트를 파싱한다."""
    used_part = usage_str.split("/", 1)[0].strip()
    match = _MEM_TOKEN_RE.match(used_part)
    if not match:
        raise ValueError(f"Unrecognized docker memory string: {usage_str!r}")
    value = float(match.group(1))
    unit = match.group(2).lower()
    multiplier = _UNIT_MULTIPLIERS.get(unit)
    if multiplier is None:
        raise ValueError(f"Unsupported memory unit {unit!r} in {usage_str!r}")
    return round(value * multiplier)


def _parse_rfc3339(ts: str) -> datetime:
    cleaned = ts.strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    # Python 3.12는 소수점 이하 6자리까지 지원하므로 나노초 자릿수를 잘라낸다.
    if "." in cleaned:
        prefix, rest = cleaned.split(".", 1)
        tz_idx = max(rest.find("+"), rest.find("-"))
        if tz_idx != -1:
            frac = rest[:tz_idx][:6]
            tz = rest[tz_idx:]
            cleaned = f"{prefix}.{frac}{tz}"
        else:
            cleaned = f"{prefix}.{rest[:6]}"
    return datetime.fromisoformat(cleaned)


def _run_cmd(cmd: list[str], *, cwd: Path = ROOT_DIR) -> str:
    proc = subprocess.run(cmd, cwd=str(cwd), capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"Command failed (exit={proc.returncode}): {' '.join(cmd)}\n{proc.stderr.strip()}")
    return proc.stdout


def _discover_compose_containers() -> dict[str, dict[str, Any]]:
    """현재 Compose 프로젝트에서 실행 중인 컨테이너 정보를 서비스명 키로 반환한다."""
    raw_ids = _run_cmd(["docker", "compose", "ps", "-q"]).strip().splitlines()
    container_ids = [cid.strip() for cid in raw_ids if cid.strip()]
    if not container_ids:
        return {}

    inspect_raw = _run_cmd(["docker", "inspect", *container_ids])
    inspected: list[dict[str, Any]] = json.loads(inspect_raw)

    by_service: dict[str, dict[str, Any]] = {}
    for entry in inspected:
        labels = (entry.get("Config") or {}).get("Labels") or {}
        service = str(labels.get("com.docker.compose.service") or entry.get("Name", "").lstrip("/"))
        by_service[service] = entry
    return by_service


def _collect_compose_docker_stats(containers_by_service: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """지정한 Compose 컨테이너들의 `docker stats` 메모리 사용량 스냅샷을 수집한다."""
    if not containers_by_service:
        return {}
    id_to_service = {info["Id"]: service for service, info in containers_by_service.items()}
    raw = _run_cmd(
        [
            "docker",
            "stats",
            "--no-stream",
            "--no-trunc",
            "--format",
            "{{json .}}",
            *id_to_service.keys(),
        ]
    )
    stats: dict[str, dict[str, Any]] = {}
    for line in raw.strip().splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        cid = row.get("ID") or row.get("Container") or ""
        service = id_to_service.get(cid)
        if service is None:
            for full_id, svc in id_to_service.items():
                if full_id.startswith(cid):
                    service = svc
                    break
        if service is None:
            continue
        mem_bytes = parse_docker_mem_bytes(str(row.get("MemUsage", "0B / 0B")))
        stats[service] = {
            "container_name": row.get("Name", ""),
            "mem_usage_raw": row.get("MemUsage", ""),
            "mem_bytes": mem_bytes,
            "mem_mib": round(mem_bytes / (1024**2), 2),
            "mem_gib": round(mem_bytes / (1024**3), 4),
            "mem_perc": row.get("MemPerc", ""),
            "cpu_perc": row.get("CPUPerc", ""),
        }
    return stats


def _measure_infinity_startup_from_container(infinity_info: dict[str, Any]) -> tuple[float | None, str]:
    """실행 중인 `infinity` 컨테이너의 웜 캐시 기동 소요 시간을 측정한다."""
    state = infinity_info.get("State") or {}
    started_raw = state.get("StartedAt")
    if not started_raw:
        return None, "missing_started_at"
    started_at = _parse_rfc3339(str(started_raw))
    cid = str(infinity_info["Id"])

    # Infinity Uvicorn 기동 완료 로그 라인의 정확한 타임스탬프를 우선 사용한다.
    proc = subprocess.run(
        ["docker", "logs", "--timestamps", "--since", str(started_raw), cid],
        capture_output=True,
        text=True,
        check=False,
    )
    combined_logs = (proc.stdout or "") + "\n" + (proc.stderr or "")
    for line in combined_logs.splitlines():
        lowered = line.lower()
        if "application startup complete" in lowered or "uvicorn running on" in lowered:
            ts_token = line.split(" ", 1)[0]
            try:
                ready_at = _parse_rfc3339(ts_token)
                if ready_at < started_at:
                    continue
                elapsed = (ready_at - started_at).total_seconds()
                return round(elapsed, 3), "docker_logs(startup_complete)"
            except ValueError:
                continue

    # 폴백: 헬스체크 최초 성공 로그 시각 사용(헬스체크 주기만큼 상한 오차 존재)
    health = state.get("Health") or {}
    for entry in health.get("Log") or []:
        if entry.get("ExitCode") == 0 and entry.get("End"):
            try:
                ready_at = _parse_rfc3339(str(entry["End"]))
                if ready_at < started_at:
                    continue
                elapsed = (ready_at - started_at).total_seconds()
                return round(elapsed, 3), "docker_health_log(first_ok)"
            except ValueError:
                continue

    return None, "unavailable"


def _restart_infinity_and_measure_startup(infinity_cid: str, *, timeout_sec: float = 120.0) -> tuple[float, str]:
    """`infinity` 컨테이너를 재시작하고 GET /health 200 응답까지의 경과 시간(초)을 측정한다."""
    started = time.perf_counter()
    _run_cmd(["docker", "restart", infinity_cid])
    deadline = started + timeout_sec
    while time.perf_counter() < deadline:
        probe = subprocess.run(
            ["docker", "exec", infinity_cid, "curl", "-fsS", "http://127.0.0.1:7997/health"],
            capture_output=True,
            text=True,
            check=False,
        )
        if probe.returncode == 0:
            elapsed = time.perf_counter() - started
            return round(elapsed, 3), "live_restart_poll(/health)"
        time.sleep(0.5)
    raise RuntimeError(f"Infinity container did not become healthy within {timeout_sec}s after restart.")


def _sample_single_container_mem_bytes(container_id: str) -> int | None:
    proc = subprocess.run(
        ["docker", "stats", "--no-stream", "--format", "{{.MemUsage}}", container_id],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        return None
    line = proc.stdout.strip().splitlines()
    if not line:
        return None
    try:
        return parse_docker_mem_bytes(line[0])
    except ValueError:
        return None


def _extract_published_service_url(
    container_info: dict[str, Any] | None,
    *,
    container_port: str = "4000/tcp",
) -> str | None:
    if not container_info:
        return None
    ports = ((container_info.get("NetworkSettings") or {}).get("Ports") or {}).get(container_port)
    if not isinstance(ports, list):
        return None
    for binding in ports:
        if not isinstance(binding, dict):
            continue
        host_port = str(binding.get("HostPort") or "").strip()
        if not host_port:
            continue
        host_ip = str(binding.get("HostIp") or "").strip()
        host = "localhost" if host_ip in ("", "0.0.0.0", "::", "[::]") else host_ip
        return f"http://{host}:{host_port}"
    return None


def _validate_gate_args(
    *,
    embed_batch_size: int,
    top_k: int,
    warmup_runs: int,
    timed_runs: int,
) -> None:
    if embed_batch_size < 1:
        raise ValueError("embed_batch_size must be >= 1.")
    if top_k < 2:
        raise ValueError("top_k must be >= 2 to verify Top-2 ranking.")
    if warmup_runs < 0:
        raise ValueError("warmup_runs must be >= 0.")
    if timed_runs < 1:
        raise ValueError("timed_runs must be >= 1.")


async def _measure_ml_latencies(
    *,
    base_url: str,
    api_key: str,
    embed_alias: str,
    rerank_alias: str,
    embed_batch_size: int,
    doc_texts: list[str],
    warmup_runs: int,
    timed_runs: int,
    infinity_cid: str,
) -> dict[str, Any]:
    embeddings = LiteLLMEmbeddings(
        base_url=base_url,
        api_key=api_key,
        model=embed_alias,
        embed_batch_size=embed_batch_size,
    )
    reranker = LiteLLMReranker(
        base_url=base_url,
        api_key=api_key,
        model=rerank_alias,
    )
    active_mem_samples: list[int] = []
    stop_sampling = asyncio.Event()

    async def _sample_active_memory() -> None:
        while not stop_sampling.is_set():
            sample = await asyncio.to_thread(_sample_single_container_mem_bytes, infinity_cid)
            if sample is not None:
                active_mem_samples.append(sample)
            try:
                await asyncio.wait_for(stop_sampling.wait(), timeout=1.0)
            except TimeoutError:
                continue

    sampler_task = asyncio.create_task(_sample_active_memory())
    try:
        t0 = time.perf_counter()
        query_vec = await embeddings.aembed_query(SCENARIO2_QUERY)
        embed_query_sec = time.perf_counter() - t0

        batch_docs = (doc_texts * ((embed_batch_size // len(doc_texts)) + 1))[:embed_batch_size]
        t0 = time.perf_counter()
        batch_vecs = await embeddings.aembed_documents(batch_docs)
        embed_batch_sec = time.perf_counter() - t0

        scores: list[float] = []
        for _ in range(warmup_runs):
            scores = await reranker.ascore(SCENARIO2_QUERY, doc_texts)

        rerank_latencies: list[float] = []
        for _ in range(timed_runs):
            t0 = time.perf_counter()
            scores = await reranker.ascore(SCENARIO2_QUERY, doc_texts)
            rerank_latencies.append(time.perf_counter() - t0)
    finally:
        stop_sampling.set()
        await sampler_task
        await embeddings.aclose()
        await reranker.aclose()

    return {
        "query_vec": query_vec,
        "embed_query_sec": embed_query_sec,
        "batch_vecs": batch_vecs,
        "embed_batch_sec": embed_batch_sec,
        "scores": scores,
        "rerank_latencies": rerank_latencies,
        "active_mem_samples": active_mem_samples,
    }


def _evaluate_full_stack_gates(
    post_stats: dict[str, dict[str, Any]],
    *,
    peak_inf_bytes: int,
    gates: dict[str, Any],
) -> float:
    missing_services = [svc for svc in FULL_STACK_SERVICES if svc not in post_stats]
    full_stack_services_present = len(missing_services) == 0
    full_stack_ram_bytes = sum(
        (
            max(int(post_stats[svc]["mem_bytes"]), peak_inf_bytes)
            if svc == "infinity"
            else int(post_stats[svc]["mem_bytes"])
        )
        for svc in FULL_STACK_SERVICES
        if svc in post_stats
    )
    full_stack_ram_gib = round(full_stack_ram_bytes / (1024**3), 4)
    full_stack_ram_pass = full_stack_services_present and full_stack_ram_gib < FULL_STACK_RAM_LIMIT_GIB
    gates["full_stack_missing_services"] = missing_services
    gates["full_stack_services_present"] = full_stack_services_present
    gates["full_stack_ram_limit_gib"] = FULL_STACK_RAM_LIMIT_GIB
    gates["full_stack_ram_gib"] = full_stack_ram_gib
    gates["full_stack_ram_pass"] = full_stack_ram_pass
    return full_stack_ram_gib


async def run_gate(
    *,
    mode: Literal["phase2a", "full"],
    base_url: str,
    api_key: str,
    embed_alias: str,
    rerank_alias: str,
    embed_batch_size: int,
    top_k: int,
    warmup_runs: int,
    timed_runs: int,
    restart_infinity: bool,
) -> tuple[int, dict[str, Any]]:
    _validate_gate_args(
        embed_batch_size=embed_batch_size,
        top_k=top_k,
        warmup_runs=warmup_runs,
        timed_runs=timed_runs,
    )

    containers = _discover_compose_containers()
    infinity_info = containers.get("infinity")
    if infinity_info is None:
        raise RuntimeError(
            "Compose service 'infinity' is not running. Start it with `docker compose up -d infinity` first."
        )

    warm_startup_sec: float | None
    if restart_infinity:
        warm_startup_sec, startup_source = _restart_infinity_and_measure_startup(str(infinity_info["Id"]))
        containers = _discover_compose_containers()
        infinity_info = containers["infinity"]
    else:
        warm_startup_sec, startup_source = _measure_infinity_startup_from_container(infinity_info)

    pre_stats = _collect_compose_docker_stats(containers)
    infinity_cid = str(infinity_info["Id"])

    candidates = BENCHMARK_CANDIDATES[:top_k]
    while len(candidates) < top_k:
        candidates.append(BENCHMARK_CANDIDATES[len(candidates) % len(BENCHMARK_CANDIDATES)])
    doc_texts = [text for _, text in candidates]
    doc_ids = [doc_id for doc_id, _ in candidates]

    ml = await _measure_ml_latencies(
        base_url=base_url,
        api_key=api_key,
        embed_alias=embed_alias,
        rerank_alias=rerank_alias,
        embed_batch_size=embed_batch_size,
        doc_texts=doc_texts,
        warmup_runs=warmup_runs,
        timed_runs=timed_runs,
        infinity_cid=infinity_cid,
    )
    query_vec: list[float] = ml["query_vec"]
    batch_vecs: list[list[float]] = ml["batch_vecs"]
    scores: list[float] = ml["scores"]
    rerank_latencies: list[float] = ml["rerank_latencies"]
    active_mem_samples: list[int] = ml["active_mem_samples"]

    post_stats = _collect_compose_docker_stats(containers)
    pre_inf_bytes = int(pre_stats.get("infinity", {}).get("mem_bytes", 0))
    post_inf_bytes = int(post_stats.get("infinity", {}).get("mem_bytes", 0))
    active_inf_peak_bytes = max(active_mem_samples) if active_mem_samples else 0
    peak_inf_bytes = max(pre_inf_bytes, active_inf_peak_bytes, post_inf_bytes)

    infinity_ram_gib = round(peak_inf_bytes / (1024**3), 4)
    ranked = sorted(zip(doc_ids, scores, strict=True), key=lambda pair: pair[1], reverse=True)
    top2_ids = [doc_id for doc_id, _ in ranked[:2]]

    rerank_p50 = percentile(rerank_latencies, 50)
    rerank_p95 = percentile(rerank_latencies, 95)
    rerank_mean = sum(rerank_latencies) / len(rerank_latencies)

    embed_dim_pass = (
        len(query_vec) == EMBEDDING_DIMENSION
        and all(math.isfinite(x) for x in query_vec)
        and len(batch_vecs) == embed_batch_size
        and all(len(v) == EMBEDDING_DIMENSION and all(math.isfinite(x) for x in v) for v in batch_vecs)
    )
    sigmoid_scale_pass = len(scores) == len(doc_texts) and all(math.isfinite(s) and 0.0 <= s <= 1.0 for s in scores)
    top2_ranking_pass = set(top2_ids) == EXPECTED_TOP2_IDS
    infinity_ram_pass = 0.0 < infinity_ram_gib < INFINITY_RAM_LIMIT_GIB
    warm_startup_pass = warm_startup_sec is not None and warm_startup_sec < WARM_STARTUP_LIMIT_SEC
    rerank_p95_pass = rerank_p95 < RERANK_P95_LIMIT_SEC

    gates: dict[str, Any] = {
        "infinity_ram_limit_gib": INFINITY_RAM_LIMIT_GIB,
        "infinity_ram_pass": infinity_ram_pass,
        "warm_startup_limit_sec": WARM_STARTUP_LIMIT_SEC,
        "warm_startup_pass": warm_startup_pass,
        "rerank_p95_limit_sec": RERANK_P95_LIMIT_SEC,
        "rerank_p95_pass": rerank_p95_pass,
        "embed_dim_pass": embed_dim_pass,
        "sigmoid_scale_pass": sigmoid_scale_pass,
        "top2_ranking_pass": top2_ranking_pass,
    }
    overall_pass = (
        infinity_ram_pass
        and warm_startup_pass
        and rerank_p95_pass
        and embed_dim_pass
        and sigmoid_scale_pass
        and top2_ranking_pass
    )
    full_stack_ram_gib: float | None = None
    if mode == "full":
        full_stack_ram_gib = _evaluate_full_stack_gates(post_stats, peak_inf_bytes=peak_inf_bytes, gates=gates)
        overall_pass = overall_pass and bool(gates["full_stack_ram_pass"])
    gates["overall_pass"] = overall_pass

    post_inf_gib = round(post_inf_bytes / (1024**3), 4)
    docker_memory: dict[str, Any] = {
        "infinity_peak_gib": infinity_ram_gib,
        "infinity_pre_gib": round(pre_inf_bytes / (1024**3), 4),
        "infinity_active_peak_gib": round(active_inf_peak_bytes / (1024**3), 4)
        if active_inf_peak_bytes
        else post_inf_gib,
        "infinity_post_gib": post_inf_gib,
        "infinity_active_samples": len(active_mem_samples),
        "non_infinity_total_gib": round(
            sum(int(s["mem_bytes"]) for svc, s in post_stats.items() if svc != "infinity") / (1024**3), 4
        ),
        "compose_total_gib": round(sum(int(s["mem_bytes"]) for s in post_stats.values()) / (1024**3), 4),
        "containers": post_stats,
    }
    if full_stack_ram_gib is not None:
        docker_memory["full_stack_10_services_gib"] = full_stack_ram_gib

    report: dict[str, Any] = {
        "mode": mode,
        "platform": f"{platform.system()}/{platform.machine()}",
        "base_url": base_url,
        "embed_alias": embed_alias,
        "rerank_alias": rerank_alias,
        "rerank_top_k": top_k,
        "infinity_startup": {
            "warm_startup_sec": warm_startup_sec,
            "source": startup_source,
            "health_status": ((infinity_info.get("State") or {}).get("Health") or {}).get("Status"),
        },
        "embedding": {
            "dimension": len(query_vec),
            "query_sec": round(float(ml["embed_query_sec"]), 4),
            "batch_size": len(batch_vecs),
            "batch_sec": round(float(ml["embed_batch_sec"]), 4),
        },
        "rerank": {
            "runs": timed_runs,
            "p50_sec": round(rerank_p50, 4),
            "p95_sec": round(rerank_p95, 4),
            "mean_sec": round(rerank_mean, 4),
            "max_sec": round(max(rerank_latencies), 4),
            "min_score": round(min(scores), 4),
            "max_score": round(max(scores), 4),
            "expected_top2": sorted(EXPECTED_TOP2_IDS),
            "actual_top2": top2_ids,
            "top5_scores": [{"id": doc_id, "score": round(score, 4)} for doc_id, score in ranked[:5]],
            "bottom2_scores": [{"id": doc_id, "score": round(score, 4)} for doc_id, score in ranked[-2:]],
        },
        "docker_memory": docker_memory,
        "gates": gates,
    }
    return (0 if overall_pass else 1), report


def _rewrite_docker_internal_host(url: str) -> str:
    return rewrite_docker_host_url(url, docker_host="litellm")


def _resolve_default_base_url(
    settings: GateSettings,
    *,
    containers: dict[str, dict[str, Any]] | None = None,
) -> str:
    env_explicit = os.environ.get("LITELLM_ML_BASE_URL", "").strip()
    if env_explicit:
        return env_explicit
    host_port = os.environ.get("LITELLM_HOST_PORT", "").strip()
    if host_port:
        return f"http://localhost:{host_port}"

    detected_containers = containers
    if detected_containers is None:
        try:
            detected_containers = _discover_compose_containers()
        except (OSError, RuntimeError, json.JSONDecodeError):
            detected_containers = {}
    published_url = _extract_published_service_url(detected_containers.get("litellm"), container_port="4000/tcp")
    if published_url:
        return published_url

    return _rewrite_docker_internal_host(settings.litellm_ml_base_url)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    settings = GateSettings()

    parser = argparse.ArgumentParser(description="Infinity ONNX Resource, Latency & Ranking Gate")
    parser.add_argument("--mode", choices=["phase2a", "full"], default="phase2a")
    parser.add_argument(
        "--base-url",
        default=None,
        help="Override LITELLM_ML_BASE_URL (e.g., http://localhost:4001)",
    )
    parser.add_argument("--api-key", default=None, help="Override LITELLM_MASTER_KEY")
    parser.add_argument("--embed-alias", default=settings.embed_alias)
    parser.add_argument("--rerank-alias", default=settings.rerank_alias)
    parser.add_argument("--embed-batch-size", type=int, default=settings.embed_batch_size)
    parser.add_argument("--top-k", type=int, default=settings.rerank_top_k)
    parser.add_argument("--warmup-runs", type=int, default=2)
    parser.add_argument("--timed-runs", type=int, default=10)
    parser.add_argument(
        "--restart-infinity",
        action="store_true",
        help="Restart infinity container and measure fresh warm-cache startup duration.",
    )
    args = parser.parse_args()

    if args.embed_batch_size < 1:
        parser.error("--embed-batch-size must be >= 1.")
    if args.top_k < 2:
        parser.error("--top-k must be >= 2.")
    if args.warmup_runs < 0:
        parser.error("--warmup-runs must be >= 0.")
    if args.timed_runs < 1:
        parser.error("--timed-runs must be >= 1.")

    resolved_base_url = (args.base_url or _resolve_default_base_url(settings)).strip()
    resolved_api_key = (args.api_key if args.api_key is not None else settings.litellm_master_key).strip()

    exit_code, report = asyncio.run(
        run_gate(
            mode=args.mode,
            base_url=resolved_base_url,
            api_key=resolved_api_key,
            embed_alias=args.embed_alias,
            rerank_alias=args.rerank_alias,
            embed_batch_size=args.embed_batch_size,
            top_k=args.top_k,
            warmup_runs=args.warmup_runs,
            timed_runs=args.timed_runs,
            restart_infinity=args.restart_infinity,
        )
    )
    print(json.dumps(report, ensure_ascii=False, indent=2))
    raise SystemExit(exit_code)


if __name__ == "__main__":
    main()

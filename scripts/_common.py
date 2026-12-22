"""`scripts/` 유틸리티가 공유하는 루트 경로, `.env` 호스트 URL/DSN 재작성 헬퍼."""

from __future__ import annotations

import os
import sys
from pathlib import Path
from urllib.parse import urlparse, urlunparse

ROOT_DIR = Path(__file__).resolve().parent.parent


def ensure_root_on_sys_path() -> Path:
    if str(ROOT_DIR) not in sys.path:
        sys.path.insert(0, str(ROOT_DIR))
    return ROOT_DIR


def is_in_docker() -> bool:
    return Path("/.dockerenv").exists()


def rewrite_docker_host_url(
    url: str,
    *,
    docker_host: str,
    host_port: int | None = None,
) -> str:
    """컨테이너 외부에서 실행 중일 때 Docker 서비스 호스트명을 `localhost`로 치환한다."""
    if is_in_docker():
        return url
    parsed = urlparse(url)
    if parsed.hostname != docker_host:
        return url
    port = host_port if host_port is not None else parsed.port
    netloc = f"localhost:{port}" if port else "localhost"
    return urlunparse(parsed._replace(netloc=netloc))


def resolve_postgres_dsn(
    *,
    cli_dsn: str | None = None,
    configured_dsn: str = "",
    default_user: str = "ops_api_rw",
    default_password: str,
    default_db: str = "ops_flow",
    default_host_port: int = 5432,
) -> str:
    """CLI 인자, 환경변수(`OPS_DB_DSN`), `.env` 순으로 호스트 실행 가능한 PostgreSQL DSN을 결정한다."""
    if cli_dsn and cli_dsn.strip():
        return cli_dsn.strip()

    explicit_env = os.environ.get("OPS_DB_DSN", "").strip()
    if explicit_env:
        return explicit_env

    in_docker = is_in_docker()
    host_port_env = os.environ.get("POSTGRES_HOST_PORT", "").strip()
    host_port = int(host_port_env) if host_port_env.isdigit() else default_host_port

    raw_dsn = configured_dsn.strip()
    if raw_dsn:
        parsed = urlparse(raw_dsn)
        should_rewrite_host = not in_docker and parsed.hostname == "postgres"
        should_override_local_port = (
            not in_docker and host_port_env.isdigit() and parsed.hostname in ("postgres", "localhost", "127.0.0.1")
        )
        if should_rewrite_host or should_override_local_port:
            user = parsed.username or default_user
            password = parsed.password or default_password
            target_host = "localhost" if parsed.hostname == "postgres" else (parsed.hostname or "localhost")
            db_path = parsed.path or f"/{default_db}"
            return urlunparse(
                (parsed.scheme or "postgresql", f"{user}:{password}@{target_host}:{host_port}", db_path, "", "", "")
            )
        return raw_dsn

    host = "postgres" if in_docker else "localhost"
    port = 5432 if in_docker else host_port
    return f"postgresql://{default_user}:{default_password}@{host}:{port}/{default_db}"

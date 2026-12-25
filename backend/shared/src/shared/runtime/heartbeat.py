from __future__ import annotations

import logging
from datetime import UTC, datetime
from pathlib import Path

logger = logging.getLogger(__name__)


def touch_heartbeat_file(path: Path | None, *, label: str = "worker") -> None:
    if path is None:
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(datetime.now(tz=UTC).isoformat(), encoding="utf-8")
    except OSError as exc:
        logger.warning(
            "%s 하트비트 파일 갱신 실패 (%s): %s",
            label,
            path,
            exc,
            extra={"event": "heartbeat_touch_failed", "label": label},
        )

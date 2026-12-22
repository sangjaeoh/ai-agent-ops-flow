from __future__ import annotations

import logging
from datetime import UTC, datetime
from pathlib import Path

logger = logging.getLogger(__name__)


def touch_heartbeat_file(path: Path | None, *, label: str = "worker") -> None:
    """컨테이너 헬스체크용 하트비트 파일의 수정 시각을 UTC ISO 시각으로 갱신한다."""
    if path is None:
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(datetime.now(tz=UTC).isoformat(), encoding="utf-8")
    except OSError as exc:
        logger.warning("%s 하트비트 파일 갱신 실패 (%s): %s", label, path, exc)

from __future__ import annotations

import os
import threading
import time
from uuid import UUID

_LOCK = threading.Lock()
_last_ms = -1
_counter = 0

_COUNTER_MAX = 0x0FFF
_MASK_48 = (1 << 48) - 1
_MASK_62 = (1 << 62) - 1


def new_uuidv7() -> UUID:
    """RFC 9562 §6.2 Method 1 단조 증가 UUIDv7을 생성한다.

    동일 밀리초 내 최대 4,096개 생성 시 12비트 카운터를 엄격 단조 증가시키며,
    카운터 오버플로 또는 OS 시계 역행 시에도 이전 생성값보다 항상 큰 UUIDv7을 보장한다.
    """
    global _last_ms, _counter

    with _LOCK:
        now_ms = time.time_ns() // 1_000_000
        if now_ms > _last_ms:
            _last_ms = now_ms
            _counter = 0
        else:
            _counter += 1
            if _counter > _COUNTER_MAX:
                _last_ms += 1
                _counter = 0
        ts_ms = _last_ms
        seq = _counter

    rand_b = int.from_bytes(os.urandom(8), "big") & _MASK_62
    value = ((ts_ms & _MASK_48) << 80) | (0x7 << 76) | ((seq & _COUNTER_MAX) << 64) | (0b10 << 62) | rand_b
    return UUID(int=value)


__all__ = ["new_uuidv7"]

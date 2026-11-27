"""In-memory caches for hot login / player lookups.

Keeps the packet threads from re-hitting SQLite for the same existence and
profile reads while a heavy new-player seed is running on another connection.
"""
from __future__ import annotations

import threading
import time
from typing import Any, Optional

_lock = threading.RLock()

# player_id -> True once known to exist in players table
_exists: set[int] = set()

# player_id -> {col_key: (mono_ts, value_tuple)}
_profile: dict[int, dict[str, tuple[float, tuple]]] = {}

# Default TTL for profile field cache (seconds). Existence is sticky until invalidate.
_PROFILE_TTL = 30.0


def mark_exists(player_id: int) -> None:
    pid = int(player_id or 0)
    if not pid:
        return
    with _lock:
        _exists.add(pid)


def player_exists(player_id: int) -> bool:
    pid = int(player_id or 0)
    if not pid:
        return False
    with _lock:
        return pid in _exists


def get_profile(player_id: int, cols_key: str) -> Optional[tuple]:
    pid = int(player_id or 0)
    if not pid:
        return None
    now = time.monotonic()
    with _lock:
        bucket = _profile.get(pid)
        if not bucket:
            return None
        hit = bucket.get(cols_key)
        if not hit:
            return None
        ts, values = hit
        if now - ts > _PROFILE_TTL:
            bucket.pop(cols_key, None)
            return None
        return values


def set_profile(player_id: int, cols_key: str, values: tuple) -> None:
    pid = int(player_id or 0)
    if not pid:
        return
    with _lock:
        _exists.add(pid)
        bucket = _profile.setdefault(pid, {})
        bucket[cols_key] = (time.monotonic(), tuple(values))


def invalidate(player_id: int) -> None:
    """Drop cached profile rows (existence stays unless forget_exists)."""
    pid = int(player_id or 0)
    if not pid:
        return
    with _lock:
        _profile.pop(pid, None)


def forget_exists(player_id: int) -> None:
    pid = int(player_id or 0)
    if not pid:
        return
    with _lock:
        _exists.discard(pid)
        _profile.pop(pid, None)


def clear() -> None:
    with _lock:
        _exists.clear()
        _profile.clear()


def stats() -> dict[str, Any]:
    with _lock:
        return {
            "exists": len(_exists),
            "profiles": sum(len(v) for v in _profile.values()),
        }

"""Ban / mute state stored in player_kv (ns=moderation).

Permanent entries use until=0. Timed entries use a unix expiry timestamp.
"""
from __future__ import annotations

import json
import logging
import re
import time
from typing import Any, Optional

from network.msg_id import MsgId
from proto.net_pb2 import (
    ForbiddenInfo,
    ForbiddenInfoNotice,
    ForbiddenType,
    PlayerOfflineReason,
    PlayerOfflineRsp,
    StatusCode,
)
import utils.db as db
from server.scene_data import get_session

logger = logging.getLogger(__name__)

_NS = "moderation"
_DURATION_RE = re.compile(
    r"^\s*(\d+)\s*([smhdw]|sec|secs|second|seconds|min|mins|minute|minutes|"
    r"h|hr|hrs|hour|hours|d|day|days|w|week|weeks)?\s*$",
    re.I,
)


def parse_duration(token: Optional[str]) -> tuple[Optional[int], Optional[str]]:
    """Parse a duration token into seconds.

    Returns (seconds, error). ``None`` seconds means permanent.
    Empty / permanent / perm / forever / 0 → permanent.
    """
    if token is None:
        return None, None
    raw = str(token).strip()
    if not raw:
        return None, None
    low = raw.lower()
    if low in ("permanent", "perm", "forever", "perma", "inf", "infinite", "-1"):
        return None, None
    if low in ("0",):
        return None, None

    m = _DURATION_RE.match(raw)
    if not m:
        return None, f"Bad duration {raw!r} (use 30m, 2h, 1d, or permanent)"
    amount = int(m.group(1))
    unit = (m.group(2) or "s").lower()
    if unit in ("s", "sec", "secs", "second", "seconds"):
        mult = 1
    elif unit in ("m", "min", "mins", "minute", "minutes"):
        mult = 60
    elif unit in ("h", "hr", "hrs", "hour", "hours"):
        mult = 3600
    elif unit in ("d", "day", "days"):
        mult = 86400
    elif unit in ("w", "week", "weeks"):
        mult = 604800
    else:
        return None, f"Bad duration unit in {raw!r}"
    secs = amount * mult
    if secs <= 0:
        return None, None
    return secs, None


def _load(player_id: int, key: str) -> Optional[dict[str, Any]]:
    raw = db.get_kv(int(player_id), _NS, key, None)
    if raw is None or raw == "" or raw == b"":
        return None
    try:
        if isinstance(raw, (bytes, bytearray)):
            raw = raw.decode("utf-8", errors="replace")
        data = json.loads(raw)
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _save(player_id: int, key: str, data: dict[str, Any]) -> None:
    db.set_kv(int(player_id), _NS, key, json.dumps(data, ensure_ascii=False))


def _clear(player_id: int, key: str) -> None:
    db.del_kv(int(player_id), _NS, key)


def _active(record: Optional[dict[str, Any]]) -> Optional[dict[str, Any]]:
    if not record:
        return None
    until = int(record.get("until") or 0)
    if until > 0 and until <= int(time.time()):
        return None
    return record


def get_ban(player_id: int) -> Optional[dict[str, Any]]:
    rec = _active(_load(player_id, "ban"))
    if rec is None and _load(player_id, "ban") is not None:
        _clear(player_id, "ban")
    return rec


def get_mute(player_id: int) -> Optional[dict[str, Any]]:
    rec = _active(_load(player_id, "mute"))
    if rec is None and _load(player_id, "mute") is not None:
        _clear(player_id, "mute")
    return rec


def is_banned(player_id: int) -> bool:
    return get_ban(player_id) is not None


def is_muted(player_id: int) -> bool:
    return get_mute(player_id) is not None


def format_sanction(record: dict[str, Any]) -> str:
    until = int(record.get("until") or 0)
    reason = str(record.get("reason") or "").strip() or "(no reason)"
    if until <= 0:
        when = "permanent"
    else:
        left = max(0, until - int(time.time()))
        when = f"until {until} (~{left}s left)"
    return f"{when}; reason: {reason}"


def set_ban(
    player_id: int,
    *,
    duration_secs: Optional[int] = None,
    reason: str = "",
    by: int = 0,
) -> dict[str, Any]:
    now = int(time.time())
    until = 0 if duration_secs is None else now + max(1, int(duration_secs))
    data = {
        "until": until,
        "reason": str(reason or "").strip(),
        "by": int(by or 0),
        "at": now,
    }
    _save(player_id, "ban", data)
    return data


def clear_ban(player_id: int) -> bool:
    if _load(player_id, "ban") is None:
        return False
    _clear(player_id, "ban")
    return True


def set_mute(
    player_id: int,
    *,
    duration_secs: Optional[int] = None,
    reason: str = "",
    by: int = 0,
) -> dict[str, Any]:
    now = int(time.time())
    until = 0 if duration_secs is None else now + max(1, int(duration_secs))
    data = {
        "until": until,
        "reason": str(reason or "").strip(),
        "by": int(by or 0),
        "at": now,
    }
    _save(player_id, "mute", data)
    return data


def clear_mute(player_id: int) -> bool:
    if _load(player_id, "mute") is None:
        return False
    _clear(player_id, "mute")
    return True


def notify_mute(session, record: dict[str, Any]) -> None:
    """Push ForbiddenInfoNotice so the client knows chat is muted."""
    notice = ForbiddenInfoNotice()
    notice.status = StatusCode.StatusCode_OK
    info = ForbiddenInfo()
    info.forbidden_type = ForbiddenType.ForbiddenType_Muted
    info.end_time = int(record.get("until") or 0)
    info.reason = str(record.get("reason") or "Muted")
    notice.forbidden_info.CopyFrom(info)
    try:
        session.send(MsgId.ForbiddenInfoNotice, notice, 0)
    except Exception as exc:
        logger.warning("ForbiddenInfoNotice failed: %s", exc)


def kick_banned(session, reason: str = "Banned") -> None:
    rsp = PlayerOfflineRsp()
    rsp.status = StatusCode.StatusCode_OK
    rsp.reason = PlayerOfflineReason.PlayerOfflineReason_KICK
    try:
        session.send(MsgId.PlayerOfflineRsp, rsp, 0)
    except Exception as exc:
        logger.warning("Kick after ban failed: %s", exc)


def kick_online(player_id: int, reason: str = "Banned") -> int:
    """Kick matching online sessions. Returns count."""
    n = 0
    for session in list(get_session()):
        if int(getattr(session, "player_id", 0) or 0) != int(player_id):
            continue
        kick_banned(session, reason)
        n += 1
    return n

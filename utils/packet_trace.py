"""Detailed client↔server packet tracing for missing-handler / reward debugging.

Writes JSONL under Config.PACKET_TRACE_DIR and mirrors high-signal lines to the
logging module. Enable/disable via Config.PACKET_TRACE_ENABLED.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from config import Config
from network.msg_id import MsgId
from proto import net_pb2

logger = logging.getLogger("packet_trace")

_id_to_name = {
    v: k
    for k, v in vars(MsgId).items()
    if not k.startswith("__") and isinstance(v, int)
}

_STATUS_NAMES = {
    v: k
    for k, v in vars(net_pb2).items()
    if k.startswith("StatusCode_") and isinstance(v, int)
}

_lock = threading.Lock()
_fh = None
_path: Optional[Path] = None


def _ensure_file():
    global _fh, _path
    if not getattr(Config, "PACKET_TRACE_ENABLED", False):
        return None
    with _lock:
        if _fh is not None:
            return _fh
        d = Path(
            os.environ.get("OF_PACKET_TRACE_DIR")
            or getattr(Config, "PACKET_TRACE_DIR", "./.of-packet-trace")
        )
        d.mkdir(parents=True, exist_ok=True)
        day = datetime.now().strftime("%Y%m%d")
        _path = d / f"packets_{day}.jsonl"
        _fh = open(_path, "a", encoding="utf-8")
        logger.info("Packet trace writing to %s", _path)
        return _fh


def msg_name(msg_id: int) -> str:
    return _id_to_name.get(msg_id, f"Unknown_{msg_id}")


def status_name(code: int) -> str:
    return _STATUS_NAMES.get(int(code), f"status_{code}")


def _is_repeated(desc) -> bool:
    # protobuf cpp vs upb: prefer label, fall back to is_repeated.
    label = getattr(desc, "label", None)
    if label is not None:
        return label == desc.LABEL_REPEATED
    return bool(getattr(desc, "is_repeated", False))


def _summarize_proto(msg) -> dict:
    """Compact field dump (scalars + short repeated counts)."""
    out = {}
    try:
        for desc, value in msg.ListFields():
            name = desc.name
            repeated = _is_repeated(desc)
            if desc.type == desc.TYPE_MESSAGE:
                if repeated:
                    out[name] = f"[{len(value)}]"
                else:
                    out[name] = _summarize_proto(value)
            elif repeated:
                seq = list(value)
                if len(seq) <= 8:
                    out[name] = seq
                else:
                    out[name] = seq[:8] + [f"…+{len(seq) - 8}"]
            else:
                out[name] = value
    except Exception as exc:
        out["_error"] = str(exc)
    return out


def parse_body(msg_id: int, data: bytes) -> Optional[dict]:
    name = msg_name(msg_id)
    cls = getattr(net_pb2, name, None)
    if cls is None or not data:
        return None
    try:
        msg = cls()
        msg.ParseFromString(data)
        summary = _summarize_proto(msg)
        if hasattr(msg, "status"):
            summary["status"] = int(msg.status)
            summary["status_name"] = status_name(msg.status)
        return summary
    except Exception as exc:
        return {"_parse_error": str(exc), "_raw_len": len(data)}


def _write(event: dict) -> None:
    fh = _ensure_file()
    if fh is None:
        return
    line = json.dumps(event, ensure_ascii=False, default=str)
    max_chars = int(getattr(Config, "PACKET_TRACE_MAX_BODY_CHARS", 4000) or 4000)
    if len(line) > max_chars:
        event = dict(event)
        if "body" in event:
            event["body"] = {"_truncated": True, "keys": list((event.get("body") or {}).keys())}
        line = json.dumps(event, ensure_ascii=False, default=str)
    with _lock:
        fh.write(line + "\n")
        fh.flush()


def _player_ctx(session) -> dict:
    if session is None:
        return {}
    dungeon = getattr(session, "dungeon", None) or (0, 0)
    return {
        "player_id": getattr(session, "player_id", 0),
        "player_name": getattr(session, "player_name", ""),
        "scene_id": getattr(session, "scene_id", 0),
        "dungeon_id": dungeon[0] if dungeon else 0,
    }


def trace(
    direction: str,
    msg_id: int,
    session=None,
    packet_id: int = 0,
    data: bytes = b"",
    *,
    note: str = "",
    extra: Optional[dict] = None,
    level: int = logging.INFO,
) -> None:
    if not getattr(Config, "PACKET_TRACE_ENABLED", False):
        return
    if msg_id in getattr(Config, "DEBUG_PACKET_PASS", ()):
        return

    focus = msg_id in getattr(Config, "PACKET_TRACE_FOCUS_MSG_IDS", ())
    body = None
    if getattr(Config, "PACKET_TRACE_LOG_BODY", True) and data:
        body = parse_body(msg_id, data)

    event: dict[str, Any] = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "dir": direction,
        "msg_id": msg_id,
        "msg": msg_name(msg_id),
        "packet_id": packet_id,
        **_player_ctx(session),
    }
    if note:
        event["note"] = note
    if body is not None:
        event["body"] = body
    if extra:
        event["extra"] = extra

    _write(event)

    status = (body or {}).get("status")
    status_s = (body or {}).get("status_name", "")
    fail = status is not None and int(status) != 1
    log_level = logging.WARNING if (fail or direction == "missing") else (
        logging.INFO if focus else logging.DEBUG
    )
    if level > log_level:
        log_level = level

    bits = [
        f"{direction.upper()} {msg_name(msg_id)}({msg_id})",
        f"pid={event.get('player_id')}",
        f"scene={event.get('scene_id')}",
    ]
    if status is not None:
        bits.append(f"status={status_s}({status})")
    if note:
        bits.append(note)
    if focus or fail or direction in ("missing", "error"):
        # Include compact body for focused / failing traffic.
        if body:
            bits.append(f"body={body}")
        if extra:
            bits.append(f"extra={extra}")
    logger.log(log_level, " | ".join(str(b) for b in bits))


def trace_missing(msg_id: int, data: bytes, session=None, packet_id: int = 0) -> None:
    trace(
        "missing",
        msg_id,
        session,
        packet_id,
        data,
        note="NO_HANDLER — client will get StatusCode_FAIL",
        level=logging.WARNING,
    )


def trace_error(
    msg_id: int,
    data: bytes,
    session=None,
    packet_id: int = 0,
    exc: str = "",
) -> None:
    trace(
        "error",
        msg_id,
        session,
        packet_id,
        data,
        note="HANDLER_EXCEPTION — client will get StatusCode_FAIL",
        extra={"exception": exc[:2000]},
        level=logging.ERROR,
    )


def log_dir() -> str:
    return str(Path(getattr(Config, "PACKET_TRACE_DIR", "./.of-packet-trace")).resolve())

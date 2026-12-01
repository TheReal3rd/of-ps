"""Detailed client↔server packet tracing for missing-handler / reward debugging.

Writes JSONL under Config.PACKET_TRACE_DIR and mirrors high-signal lines to the
logging module. Enable/disable via Config.PACKET_TRACE_ENABLED.

Tracing sits on the packet send/recv hot path, so the caller does the bare
minimum: a few getattr() to snapshot the player context, then an enqueue. A
single background thread does the protobuf parse, JSON encode, and the file
write with a batched flush. The queue is bounded and drops on overflow, so a
slow disk can never stall a game thread.
"""
from __future__ import annotations

import atexit
import json
import logging
import os
import queue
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

# Background writer. The hot path only enqueues; the worker parses + writes.
_QUEUE_MAX = 20000
_queue: "queue.Queue" = queue.Queue(maxsize=_QUEUE_MAX)
_writer_started = False
_writer_lock = threading.Lock()
_dropped = 0
_reported_dropped = 0
_drop_lock = threading.Lock()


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


def _start_writer() -> None:
    global _writer_started
    if _writer_started:
        return
    with _writer_lock:
        if _writer_started:
            return
        threading.Thread(target=_writer_loop, name="packet-trace", daemon=True).start()
        _writer_started = True
        atexit.register(lambda: flush(0.5))


def _note_drop() -> None:
    global _dropped
    with _drop_lock:
        _dropped += 1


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


def _format_line(event: dict) -> str:
    line = json.dumps(event, ensure_ascii=False, default=str)
    max_chars = int(getattr(Config, "PACKET_TRACE_MAX_BODY_CHARS", 4000) or 4000)
    if len(line) > max_chars:
        event = dict(event)
        if "body" in event:
            event["body"] = {"_truncated": True, "keys": list((event.get("body") or {}).keys())}
        line = json.dumps(event, ensure_ascii=False, default=str)
    return line


def _writer_loop() -> None:
    """Drain trace jobs, parse + write them, and flush in batches."""
    global _reported_dropped
    while True:
        try:
            job = _queue.get()
            batch = [job]
            deadline = time.monotonic() + 0.05
            while time.monotonic() < deadline and len(batch) < 500:
                try:
                    batch.append(_queue.get_nowait())
                except queue.Empty:
                    break
            fh = _ensure_file()
            waiters = []
            for item in batch:
                done = item.get("__flush__") if isinstance(item, dict) else None
                if done is not None:
                    waiters.append(done)
                    continue
                try:
                    _emit(item, fh)
                except Exception:
                    pass
            # Surface overflow once per batch so dropped traffic is visible.
            with _drop_lock:
                dropped = _dropped
            if fh is not None and dropped != _reported_dropped:
                note = {
                    "ts": datetime.now(timezone.utc).isoformat(),
                    "dir": "meta",
                    "msg_id": 0,
                    "msg": "trace_overflow",
                    "note": f"dropped {dropped - _reported_dropped} traced packets (queue full)",
                }
                try:
                    fh.write(_format_line(note) + "\n")
                except Exception:
                    pass
                _reported_dropped = dropped
            if fh is not None:
                try:
                    fh.flush()
                except Exception:
                    pass
            for done in waiters:
                done.set()
        except Exception:
            time.sleep(0.05)


def flush(timeout: float = 2.0) -> bool:
    """Wait until queued trace lines are written. For shutdown and tests."""
    if not _writer_started:
        return True
    done = threading.Event()
    try:
        _queue.put_nowait({"__flush__": done})
    except queue.Full:
        return False
    return done.wait(timeout)


def _emit(job: dict, fh) -> None:
    """Parse the body, write the JSONL line, and mirror to the logger."""
    direction = job["dir"]
    msg_id = job["msg_id"]
    data = job.get("data") or b""
    note = job.get("note") or ""
    extra = job.get("extra")
    level = job.get("level", logging.INFO)
    focus = msg_id in getattr(Config, "PACKET_TRACE_FOCUS_MSG_IDS", ())

    body = None
    if getattr(Config, "PACKET_TRACE_LOG_BODY", True) and data:
        body = parse_body(msg_id, data)

    event: dict[str, Any] = {
        "ts": job["ts"],
        "dir": direction,
        "msg_id": msg_id,
        "msg": msg_name(msg_id),
        "packet_id": job.get("packet_id", 0),
        **job.get("ctx", {}),
    }
    if note:
        event["note"] = note
    if body is not None:
        event["body"] = body
    if extra:
        event["extra"] = extra

    if fh is not None:
        fh.write(_format_line(event) + "\n")

    status = (body or {}).get("status")
    status_s = (body or {}).get("status_name", "")
    fail = status is not None and int(status) != 1
    log_level = logging.WARNING if (fail or direction == "missing") else (
        logging.INFO if focus else logging.DEBUG
    )
    if level > log_level:
        log_level = level
    if not logger.isEnabledFor(log_level):
        return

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
        if body:
            bits.append(f"body={body}")
        if extra:
            bits.append(f"extra={extra}")
    logger.log(log_level, " | ".join(str(b) for b in bits))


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
    # Hot path: bail fast when disabled or the message is on the pass list, then
    # snapshot the player context and enqueue. Parsing and disk I/O happen on
    # the background writer so a game thread never blocks on a trace.
    if not getattr(Config, "PACKET_TRACE_ENABLED", False):
        return
    if msg_id in getattr(Config, "DEBUG_PACKET_PASS", ()):
        return
    _start_writer()
    job = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "dir": direction,
        "msg_id": msg_id,
        "packet_id": packet_id,
        "ctx": _player_ctx(session),
        # Callers pass immutable bytes (serialized / sliced copy); keep the ref.
        "data": data if isinstance(data, bytes) else (bytes(data) if data else b""),
        "note": note,
        "extra": extra,
        "level": level,
    }
    try:
        _queue.put_nowait(job)
    except queue.Full:
        _note_drop()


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

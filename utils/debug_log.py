"""Debug-mode log file.

When debug mode is on, Python logs and handler actions are appended to
``logs/<YYYY-MM-DD>-log.json``. Each line is one JSON object. A background
thread does the writing. Callers only enqueue, and a full queue drops the
record instead of waiting, so disk trouble cannot stall the server.
"""
from __future__ import annotations

import atexit
import json
import logging
import os
import queue
import threading
import time
from datetime import datetime
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
_QUEUE_MAX = 8192
_PROJECT_PREFIXES = (
    "handlers",
    "http_server",
    "network",
    "server",
    "utils",
    "main",
    "config",
    "packet_trace",
    "__main__",
    "debug_log",
)

_queue: queue.Queue = queue.Queue(maxsize=_QUEUE_MAX)
_writer_lock = threading.Lock()
_writer_started = False
_dropped = 0
_reported_dropped = 0
_drop_lock = threading.Lock()
_cache_value = False
_cache_until = 0.0
_tls = threading.local()
_file = None
_file_day = ""
_installed = False


def _log_dir() -> Path:
    override = os.environ.get("OF_DEBUG_LOG_DIR", "").strip()
    return Path(override) if override else _ROOT / "logs"


def current_path() -> Path:
    day = datetime.now().strftime("%Y-%m-%d")
    return _log_dir() / f"{day}-log.json"


def invalidate() -> None:
    global _cache_until
    _cache_until = 0.0


def _read_enabled() -> bool:
    env = os.environ.get("OF_DEBUG", "").strip().lower()
    if env in ("1", "true", "on", "yes"):
        return True
    if env in ("0", "false", "off", "no"):
        return False
    from utils import server_options

    return bool(server_options.debug_enabled())


def enabled() -> bool:
    """Cached for a second. Never logs and never raises."""
    global _cache_value, _cache_until
    if getattr(_tls, "busy", False):
        return _cache_value
    now = time.monotonic()
    if now < _cache_until:
        return _cache_value
    _tls.busy = True
    try:
        value = _read_enabled()
    except Exception:
        value = _cache_value
    finally:
        _tls.busy = False
    _cache_value = bool(value)
    _cache_until = now + 1.0
    return _cache_value


def _note_drop() -> None:
    global _dropped
    with _drop_lock:
        _dropped += 1


def event(payload: dict) -> None:
    """Enqueue one record. Returns immediately and never raises."""
    try:
        if not enabled():
            return
        row = dict(payload)
        row.setdefault("ts", datetime.now().isoformat(timespec="milliseconds"))
        _queue.put_nowait(row)
    except queue.Full:
        _note_drop()
    except Exception:
        pass


def handler_action(
    *,
    msg_id: int,
    msg: str,
    handler: str,
    session,
    packet_id: int,
    ok: bool,
    ms: float,
    error: str = "",
) -> None:
    if not enabled():
        return
    player_id = 0
    player_name = ""
    scene_id = 0
    try:
        if session is not None:
            player_id = int(getattr(session, "player_id", 0) or 0)
            player_name = str(getattr(session, "player_name", "") or "")[:64]
            scene_id = int(getattr(session, "scene_id", 0) or 0)
    except Exception:
        pass
    event(
        {
            "kind": "handler",
            "msg_id": int(msg_id),
            "msg": str(msg or "")[:80],
            "handler": str(handler or "")[:160],
            "player_id": player_id,
            "player_name": player_name,
            "scene_id": scene_id,
            "packet_id": int(packet_id or 0),
            "ok": bool(ok),
            "ms": round(float(ms), 3),
            "error": str(error or "")[:2000],
        }
    )


def http_action(method: str, path: str, status: int, ms: float, error: str = "") -> None:
    if not enabled():
        return
    event(
        {
            "kind": "http",
            "method": str(method or "")[:16],
            "path": str(path or "").split("?", 1)[0][:300],
            "status": int(status or 0),
            "ms": round(float(ms), 3),
            "error": str(error or "")[:500],
        }
    )


def _project_logger(name: str) -> bool:
    return name == "root" or name.startswith(_PROJECT_PREFIXES)


class _FileLogHandler(logging.Handler):
    def emit(self, record: logging.LogRecord) -> None:
        try:
            if not enabled():
                return
            if record.levelno < logging.INFO and not _project_logger(record.name):
                return
            message = record.getMessage()
            if len(message) > 4000:
                message = message[:4000] + "…"
            error = ""
            if record.exc_info:
                error = logging.Formatter().formatException(record.exc_info)
                if len(error) > 4000:
                    error = error[:4000] + "…"
            event(
                {
                    "kind": "log",
                    "level": record.levelname,
                    "logger": record.name,
                    "message": message,
                    "error": error,
                }
            )
        except Exception:
            pass


def install() -> None:
    """Start the writer and attach the logging handler. Safe to call twice."""
    global _installed
    _start_writer()
    root = logging.getLogger()
    if not any(isinstance(handler, _FileLogHandler) for handler in root.handlers):
        handler = _FileLogHandler(level=logging.DEBUG)
        root.addHandler(handler)
    _installed = True
    if enabled():
        # Create the folder at boot, before the first handler action arrives.
        _log_dir().mkdir(parents=True, exist_ok=True)
        event(
            {
                "kind": "log",
                "level": "INFO",
                "logger": "debug_log",
                "message": "Logging started",
            }
        )


def _start_writer() -> None:
    global _writer_started
    with _writer_lock:
        if _writer_started:
            return
        threading.Thread(target=_loop, name="debug-log", daemon=True).start()
        _writer_started = True
        atexit.register(_shutdown)


def _open_file():
    global _file, _file_day
    day = datetime.now().strftime("%Y-%m-%d")
    if _file is not None and _file_day == day:
        return _file
    if _file is not None:
        try:
            _file.close()
        except Exception:
            pass
        _file = None
    path = _log_dir() / f"{day}-log.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    _file = open(path, "a", encoding="utf-8")
    _file_day = day
    return _file


def _close_file() -> None:
    global _file, _file_day
    if _file is not None:
        try:
            _file.close()
        except Exception:
            pass
    _file = None
    _file_day = ""


def _write_rows(rows: list[dict]) -> None:
    global _reported_dropped
    if not rows and _dropped == _reported_dropped:
        return
    with _drop_lock:
        dropped = _dropped
    if dropped != _reported_dropped:
        rows = list(rows)
        rows.append(
            {
                "ts": datetime.now().isoformat(timespec="milliseconds"),
                "kind": "log",
                "level": "WARNING",
                "logger": "debug_log",
                "message": f"Dropped {dropped - _reported_dropped} debug records because the log queue was full",
                "error": "",
            }
        )
        _reported_dropped = dropped
    if not rows:
        return
    fh = _open_file()
    for row in rows:
        line = json.dumps(row, ensure_ascii=False, default=str, separators=(",", ":"))
        if len(line) > 12000:
            line = line[:12000] + "…"
        fh.write(line + "\n")
    fh.flush()


def _loop() -> None:
    while True:
        try:
            item = _queue.get()
            batch = [item]
            deadline = time.monotonic() + 0.05
            while time.monotonic() < deadline and len(batch) < 200:
                try:
                    batch.append(_queue.get_nowait())
                except queue.Empty:
                    time.sleep(0.01)
            flushes = []
            rows = []
            for entry in batch:
                if isinstance(entry, tuple) and entry and entry[0] == "__flush__":
                    flushes.append(entry[1])
                elif isinstance(entry, dict):
                    rows.append(entry)
            try:
                _write_rows(rows)
            except Exception:
                _close_file()
            for done in flushes:
                done.set()
        except Exception:
            time.sleep(0.05)


def flush(timeout: float = 1.0) -> bool:
    """Wait until queued records are written. For shutdown and tests."""
    if not _writer_started:
        return True
    done = threading.Event()
    try:
        _queue.put_nowait(("__flush__", done))
    except queue.Full:
        return False
    return done.wait(timeout)


def _shutdown() -> None:
    try:
        flush(0.5)
    except Exception:
        pass

"""Coordinate concurrent logins so heavy DB work does not starve peers.

Autosave (especially IN_MEMORY full backups) must not run while any session is
inside the login handshake (VerifyLoginToken → PlayerMainData).
"""
from __future__ import annotations

import threading
from contextlib import contextmanager

_lock = threading.Lock()
_login_busy = 0


def login_busy_count() -> int:
    with _lock:
        return int(_login_busy)


def is_login_busy() -> bool:
    return login_busy_count() > 0


@contextmanager
def login_critical():
    """Mark this thread as inside the login handshake."""
    global _login_busy
    with _lock:
        _login_busy += 1
    try:
        yield
    finally:
        with _lock:
            _login_busy = max(0, _login_busy - 1)

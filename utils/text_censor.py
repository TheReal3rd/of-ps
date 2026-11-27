"""Configurable chat / nickname / bio censorship.

Word list: profanity_words.json (plus censorship.extra_words in server_options.json).
"""
from __future__ import annotations

import json
import logging
import os
import re
import threading
from pathlib import Path
from typing import Iterable, Optional

from utils import server_options

logger = logging.getLogger(__name__)

_DEFAULT_WORDS_PATH = Path(__file__).resolve().parent.parent / "profanity_words.json"
_lock = threading.RLock()
_cached_mtime: float = -1.0
_cached_path: str = ""
_cached_words: tuple[str, ...] = ()
_cached_patterns: tuple[re.Pattern[str], ...] = ()

_LEET = str.maketrans(
    {
        "@": "a",
        "4": "a",
        "8": "b",
        "(": "c",
        "3": "e",
        "1": "i",
        "!": "i",
        "0": "o",
        "$": "s",
        "5": "s",
        "7": "t",
    }
)


def words_path() -> Path:
    override = os.environ.get("OF_PROFANITY_WORDS")
    if override:
        return Path(override)
    cfg = server_options.censorship()
    custom = str(cfg.get("word_list_file") or "").strip()
    if custom:
        p = Path(custom)
        if not p.is_absolute():
            p = _DEFAULT_WORDS_PATH.parent / p
        return p
    return _DEFAULT_WORDS_PATH


def _normalize(text: str) -> str:
    # Collapse separators often used to evade filters: f.u.c.k / f u c k
    t = (text or "").lower().translate(_LEET)
    t = re.sub(r"[\s\W_]+", "", t, flags=re.UNICODE)
    return t


def _load_file_words(path: Path) -> list[str]:
    if not path.is_file():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        logger.warning("Failed to load profanity list %s: %s", path, exc)
        return []
    if isinstance(data, dict):
        words = data.get("words") or []
    elif isinstance(data, list):
        words = data
    else:
        return []
    out = []
    for w in words:
        s = str(w or "").strip().lower()
        if s:
            out.append(s)
    return out


def _refresh_cache() -> None:
    global _cached_mtime, _cached_path, _cached_words, _cached_patterns
    path = words_path()
    try:
        mtime = path.stat().st_mtime if path.is_file() else 0.0
    except OSError:
        mtime = 0.0
    extra = [
        str(w).strip().lower()
        for w in (server_options.censorship().get("extra_words") or [])
        if str(w).strip()
    ]
    key = f"{path}:{mtime}:{','.join(sorted(extra))}"
    if key == _cached_path and _cached_words:
        return

    words = sorted(set(_load_file_words(path) + extra), key=len, reverse=True)
    patterns: list[re.Pattern[str]] = []
    for w in words:
        if not w:
            continue
        # Latin/digit tokens: word-ish boundaries. CJK / phrases: substring.
        if re.fullmatch(r"[a-z0-9' ]+", w):
            parts = [re.escape(p) for p in w.split() if p]
            if not parts:
                continue
            body = r"[\W_]*".join(parts)
            patterns.append(
                re.compile(rf"(?i)(?<![a-z0-9]){body}(?![a-z0-9])")
            )
        else:
            patterns.append(re.compile(re.escape(w), re.IGNORECASE))

    _cached_mtime = mtime
    _cached_path = key
    _cached_words = tuple(words)
    _cached_patterns = tuple(patterns)


def contains_profanity(text: str) -> bool:
    if not text:
        return False
    with _lock:
        _refresh_cache()
        patterns = _cached_patterns
        words = _cached_words
    if not words:
        return False
    if any(p.search(text) for p in patterns):
        return True
    # Normalized fallback catches spaced / punctuated Latin evasions.
    norm = _normalize(text)
    for w in words:
        nw = _normalize(w)
        if nw and nw in norm:
            return True
    return False


def censor_text(text: str, replacement: Optional[str] = None) -> str:
    """Replace matched terms. Returns original text if nothing matched."""
    if not text:
        return text
    cfg = server_options.censorship()
    repl = replacement
    if repl is None:
        repl = str(cfg.get("replacement") or "***")
    with _lock:
        _refresh_cache()
        patterns = _cached_patterns
    out = text
    for p in patterns:
        out = p.sub(repl, out)
    return out


def check_text(text: str, *, channel: str) -> tuple[bool, str, Optional[str]]:
    """Return (allowed, text_to_use, reject_reason).

    channel: ``chat`` | ``nickname`` | ``bio``
    """
    cfg = server_options.censorship()
    if not cfg.get("enabled"):
        return True, text, None
    channel_key = {
        "chat": "chat",
        "nickname": "nickname",
        "nick": "nickname",
        "bio": "bio",
        "sign": "bio",
    }.get(str(channel or "").lower(), "")
    if not channel_key or not cfg.get(channel_key, True):
        return True, text, None
    if not contains_profanity(text):
        return True, text, None

    mode = str(cfg.get("mode") or "block").lower()
    if mode == "replace":
        return True, censor_text(text), None
    return False, text, "profanity"


def is_enforced(channel: str) -> bool:
    cfg = server_options.censorship()
    if not cfg.get("enabled"):
        return False
    key = {
        "chat": "chat",
        "nickname": "nickname",
        "nick": "nickname",
        "bio": "bio",
        "sign": "bio",
    }.get(str(channel or "").lower(), "")
    return bool(key and cfg.get(key, True))

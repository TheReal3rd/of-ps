"""Runtime server options loaded from server_options.json.

Reload on each read so edits apply without restarting (same pattern as admin.json).
Override path with OF_SERVER_OPTIONS.
"""
from __future__ import annotations

import json
import logging
import os
import tempfile
import threading
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

_DEFAULT_PATH = Path(__file__).resolve().parent.parent / "server_options.json"
_file_lock = threading.RLock()

_DEFAULTS: dict[str, Any] = {
    "show_staff_role_tags": True,
    "staff_tag_admin": "[ADMIN]",
    "staff_tag_mod": "[MOD]",
    "discord_report_webhook": {
        "enabled": False,
        "url": "",
        "username": "OverField Reports",
    },
    "censorship": {
        "enabled": False,
        "chat": True,
        "nickname": True,
        "bio": True,
        "mode": "block",
        "replacement": "***",
        "extra_words": [],
        "word_list_file": "profanity_words.json",
    },
    # When enabled: register with email + auth code; login requires existing account.
    # When disabled: testing login may auto-create accounts (see auto_create_accounts).
    "email_login": {
        "enabled": False,
        "auto_create_accounts": True,
        "smtp_host": "smtp.gmail.com",
        "smtp_port": 587,
        "smtp_use_tls": True,
        "smtp_user": "",
        "smtp_password": "",
        "from_email": "",
        "from_name": "OverField",
        "code_ttl_sec": 600,
        "code_length": 6,
        "resend_cooldown_sec": 60,
    },
    # Login transport + credential hardening (TLS, hashing, rate limits, tokens).
    # ssl_enabled defaults False so mitmproxy Redirect.py can forward to
    # http://127.0.0.1 — turn True only for direct HTTPS (no mitm redirect).
    "login_security": {
        "ssl_enabled": False,
        "ssl_cert_file": "certs/login.crt",
        "ssl_key_file": "certs/login.key",
        "ssl_auto_generate": True,
        "ssl_hostnames": [],
        "verify_token": True,
        "min_password_length": 8,
        "pbkdf2_iterations": 260000,
        "rate_limit_attempts": 10,
        "rate_limit_window_sec": 60,
        "trust_x_forwarded_for": False,
        "allow_remember_password": False,
    },
    # Game-only split tunnel. Off: listen on all interfaces and advertise OF_GATE_IP.
    # On: game ports bind the WireGuard address; clients dial 127.0.0.1 through a local hop.
    "game_tunnel": {
        "enabled": False,
        "listen_ip": "10.66.0.1",
        "client_hop_ip": "127.0.0.1",
        "wg_port": 51820,
        "network": "10.66.0.0/24",
        "public_endpoint": "",
    },
    # When on, two different limited gacha banners replace the fixed event balls
    # and change on the first day of each month.
    "gacha": {
        "rotate_banners": False,
        # Two gacha-ball machines, chosen for the calendar month, and published
        # as a content pack the launcher downloads.
        "rotate_balls": True,
    },
    # When on, logs and handler actions are appended to logs/<date>-log.json.
    # On by default so the logs folder exists from the first boot.
    "debug": {
        "enabled": True,
    },
}

# Flat keys used by Config Manager / callers.
FLAT_KEYS = (
    "SHOW_STAFF_ROLE_TAGS",
    "STAFF_TAG_ADMIN",
    "STAFF_TAG_MOD",
    "DISCORD_REPORT_WEBHOOK_ENABLED",
    "DISCORD_REPORT_WEBHOOK_URL",
    "DISCORD_REPORT_WEBHOOK_USERNAME",
    "CENSORSHIP_ENABLED",
    "CENSORSHIP_CHAT",
    "CENSORSHIP_NICKNAME",
    "CENSORSHIP_BIO",
    "CENSORSHIP_MODE",
    "EMAIL_LOGIN_ENABLED",
    "EMAIL_LOGIN_AUTO_CREATE",
    "EMAIL_LOGIN_SMTP_HOST",
    "EMAIL_LOGIN_SMTP_PORT",
    "EMAIL_LOGIN_SMTP_USE_TLS",
    "EMAIL_LOGIN_SMTP_USER",
    "EMAIL_LOGIN_SMTP_PASSWORD",
    "EMAIL_LOGIN_FROM_EMAIL",
    "EMAIL_LOGIN_FROM_NAME",
    "LOGIN_SSL_ENABLED",
    "LOGIN_SSL_CERT_FILE",
    "LOGIN_SSL_KEY_FILE",
    "LOGIN_VERIFY_TOKEN",
    "LOGIN_MIN_PASSWORD_LENGTH",
    "GAME_TUNNEL_ENABLED",
    "GAME_TUNNEL_ENDPOINT",
    "GACHA_BANNER_ROTATE",
    "GACHA_BALL_ROTATE",
    "DEBUG_ENABLED",
)

_NESTED_SECTIONS = (
    "discord_report_webhook",
    "censorship",
    "email_login",
    "login_security",
    "game_tunnel",
    "gacha",
    "debug",
)


def config_path() -> Path:
    override = os.environ.get("OF_SERVER_OPTIONS")
    return Path(override) if override else _DEFAULT_PATH


def _merge_section(default: dict[str, Any], raw: Any) -> dict[str, Any]:
    out = dict(default)
    if isinstance(raw, dict):
        out.update(raw)
    return out


def _normalize_email_login(raw: Any) -> dict[str, Any]:
    mail = _merge_section(_DEFAULTS["email_login"], raw)
    mail["enabled"] = bool(mail.get("enabled", False))
    mail["auto_create_accounts"] = bool(mail.get("auto_create_accounts", True))
    mail["smtp_host"] = str(mail.get("smtp_host") or "smtp.gmail.com").strip()
    try:
        mail["smtp_port"] = int(mail.get("smtp_port") or 587)
    except (TypeError, ValueError):
        mail["smtp_port"] = 587
    mail["smtp_use_tls"] = bool(mail.get("smtp_use_tls", True))
    mail["smtp_user"] = str(mail.get("smtp_user") or "").strip()
    mail["smtp_password"] = str(mail.get("smtp_password") or "")
    mail["from_email"] = str(mail.get("from_email") or "").strip()
    mail["from_name"] = str(mail.get("from_name") or "OverField").strip() or "OverField"
    try:
        mail["code_ttl_sec"] = max(60, int(mail.get("code_ttl_sec") or 600))
    except (TypeError, ValueError):
        mail["code_ttl_sec"] = 600
    try:
        mail["code_length"] = min(8, max(4, int(mail.get("code_length") or 6)))
    except (TypeError, ValueError):
        mail["code_length"] = 6
    try:
        mail["resend_cooldown_sec"] = max(
            15, int(mail.get("resend_cooldown_sec") or 60)
        )
    except (TypeError, ValueError):
        mail["resend_cooldown_sec"] = 60
    return mail


def _normalize_login_security(raw: Any) -> dict[str, Any]:
    sec = _merge_section(_DEFAULTS["login_security"], raw)
    sec["ssl_enabled"] = bool(sec.get("ssl_enabled", False))
    sec["ssl_cert_file"] = str(sec.get("ssl_cert_file") or "certs/login.crt")
    sec["ssl_key_file"] = str(sec.get("ssl_key_file") or "certs/login.key")
    sec["ssl_auto_generate"] = bool(sec.get("ssl_auto_generate", True))
    hosts = sec.get("ssl_hostnames") or []
    if not isinstance(hosts, list):
        hosts = []
    sec["ssl_hostnames"] = [str(x).strip() for x in hosts if str(x).strip()]
    sec["verify_token"] = bool(sec.get("verify_token", True))
    try:
        sec["min_password_length"] = max(4, int(sec.get("min_password_length") or 8))
    except (TypeError, ValueError):
        sec["min_password_length"] = 8
    try:
        sec["pbkdf2_iterations"] = max(
            100_000, int(sec.get("pbkdf2_iterations") or 260000)
        )
    except (TypeError, ValueError):
        sec["pbkdf2_iterations"] = 260000
    try:
        sec["rate_limit_attempts"] = max(1, int(sec.get("rate_limit_attempts") or 10))
    except (TypeError, ValueError):
        sec["rate_limit_attempts"] = 10
    try:
        sec["rate_limit_window_sec"] = max(
            5, int(sec.get("rate_limit_window_sec") or 60)
        )
    except (TypeError, ValueError):
        sec["rate_limit_window_sec"] = 60
    sec["trust_x_forwarded_for"] = bool(sec.get("trust_x_forwarded_for", False))
    sec["allow_remember_password"] = bool(sec.get("allow_remember_password", False))
    return sec


def _normalize_game_tunnel(raw: Any) -> dict[str, Any]:
    tun = _merge_section(_DEFAULTS["game_tunnel"], raw)
    tun["enabled"] = bool(tun.get("enabled", False))
    tun["listen_ip"] = str(tun.get("listen_ip") or "10.66.0.1").strip()
    # Players always dial their own machine. The hop is what reaches the server.
    tun["client_hop_ip"] = "127.0.0.1"
    try:
        tun["wg_port"] = min(65535, max(1, int(tun.get("wg_port") or 51820)))
    except (TypeError, ValueError):
        tun["wg_port"] = 51820
    tun["network"] = str(tun.get("network") or "10.66.0.0/24").strip()
    tun["public_endpoint"] = str(tun.get("public_endpoint") or "").strip()
    return tun


def _normalize_gacha(raw: Any) -> dict[str, Any]:
    gacha = _merge_section(_DEFAULTS["gacha"], raw)
    gacha["rotate_banners"] = bool(gacha.get("rotate_banners", False))
    gacha["rotate_balls"] = bool(gacha.get("rotate_balls", True))
    return gacha


def _normalize_debug(raw: Any) -> dict[str, Any]:
    dbg = _merge_section(_DEFAULTS["debug"], raw)
    dbg["enabled"] = bool(dbg.get("enabled", True))
    return dbg


def _deep_defaults(data: dict[str, Any]) -> dict[str, Any]:
    out = dict(_DEFAULTS)
    out.update(
        {k: v for k, v in data.items() if k not in _NESTED_SECTIONS}
    )
    out["discord_report_webhook"] = _merge_section(
        _DEFAULTS["discord_report_webhook"], data.get("discord_report_webhook")
    )
    cens = _merge_section(_DEFAULTS["censorship"], data.get("censorship"))
    extras = cens.get("extra_words") or []
    if not isinstance(extras, list):
        extras = []
    cens["extra_words"] = [str(x) for x in extras if str(x).strip()]
    mode = str(cens.get("mode") or "block").lower()
    if mode not in ("block", "replace"):
        mode = "block"
    cens["mode"] = mode
    out["censorship"] = cens
    out["email_login"] = _normalize_email_login(data.get("email_login"))
    out["login_security"] = _normalize_login_security(data.get("login_security"))
    out["game_tunnel"] = _normalize_game_tunnel(data.get("game_tunnel"))
    out["gacha"] = _normalize_gacha(data.get("gacha"))
    out["debug"] = _normalize_debug(data.get("debug"))
    return out


def ensure_file() -> bool:
    """Write server_options.json with defaults when it is missing.

    Returns True if the file was created. Existing files are left untouched.
    """
    path = config_path()
    if path.is_file():
        return False
    try:
        save(_deep_defaults({}))
        logger.info("Created default server options at %s", path)
        return True
    except OSError as exc:
        logger.warning("Could not create server options %s: %s", path, exc)
        return False


def load() -> dict[str, Any]:
    path = config_path()
    if not path.is_file():
        return _deep_defaults({})
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("server_options.json root must be an object")
        return _deep_defaults(data)
    except Exception as exc:
        logger.warning("Failed to load server options %s: %s", path, exc)
        return _deep_defaults({})


def save(data: dict[str, Any]) -> None:
    """Atomically write server_options.json."""
    payload = _deep_defaults(data if isinstance(data, dict) else {})
    payload["show_staff_role_tags"] = bool(payload.get("show_staff_role_tags", True))
    payload["staff_tag_admin"] = str(payload.get("staff_tag_admin") or "[ADMIN]")
    payload["staff_tag_mod"] = str(payload.get("staff_tag_mod") or "[MOD]")
    hook = payload["discord_report_webhook"]
    payload["discord_report_webhook"] = {
        "enabled": bool(hook.get("enabled", False)),
        "url": str(hook.get("url") or ""),
        "username": str(hook.get("username") or "OverField Reports"),
    }
    cens = payload["censorship"]
    payload["censorship"] = {
        "enabled": bool(cens.get("enabled", False)),
        "chat": bool(cens.get("chat", True)),
        "nickname": bool(cens.get("nickname", True)),
        "bio": bool(cens.get("bio", True)),
        "mode": str(cens.get("mode") or "block"),
        "replacement": str(cens.get("replacement") or "***"),
        "extra_words": list(cens.get("extra_words") or []),
        "word_list_file": str(cens.get("word_list_file") or "profanity_words.json"),
    }
    payload["email_login"] = _normalize_email_login(payload.get("email_login"))
    payload["login_security"] = _normalize_login_security(
        payload.get("login_security")
    )
    payload["game_tunnel"] = _normalize_game_tunnel(payload.get("game_tunnel"))
    payload["gacha"] = _normalize_gacha(payload.get("gacha"))
    payload["debug"] = _normalize_debug(payload.get("debug"))
    text = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
    path = config_path()
    with _file_lock:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            dir=str(path.parent), prefix=".server_options.", suffix=".tmp"
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(text)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_name, path)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise


def show_staff_role_tags() -> bool:
    return bool(load().get("show_staff_role_tags", True))


def staff_tag_admin() -> str:
    return str(load().get("staff_tag_admin") or "[ADMIN]").strip()


def staff_tag_mod() -> str:
    return str(load().get("staff_tag_mod") or "[MOD]").strip()


def discord_report_webhook() -> dict[str, Any]:
    hook = load().get("discord_report_webhook") or {}
    if not isinstance(hook, dict):
        return dict(_DEFAULTS["discord_report_webhook"])
    # Prefer env so secrets are not committed in server_options.json.
    env_url = str(os.environ.get("OF_DISCORD_WEBHOOK") or "").strip()
    url = env_url or str(hook.get("url") or "").strip()
    return {
        "enabled": bool(hook.get("enabled", False)),
        "url": url,
        "username": str(hook.get("username") or "OverField Reports").strip()
        or "OverField Reports",
    }


def censorship() -> dict[str, Any]:
    cens = load().get("censorship") or {}
    if not isinstance(cens, dict):
        return dict(_DEFAULTS["censorship"])
    return dict(cens)


def email_login() -> dict[str, Any]:
    mail = load().get("email_login") or {}
    if not isinstance(mail, dict):
        return dict(_DEFAULTS["email_login"])
    return _normalize_email_login(mail)


def email_login_enabled() -> bool:
    return bool(email_login().get("enabled", False))


def testing_auto_create_enabled() -> bool:
    """Allow username+password login to create accounts when email_login is off."""
    if email_login_enabled():
        return False
    return bool(email_login().get("auto_create_accounts", True))


def login_security() -> dict[str, Any]:
    sec = load().get("login_security") or {}
    if not isinstance(sec, dict):
        return dict(_DEFAULTS["login_security"])
    return _normalize_login_security(sec)


def game_tunnel() -> dict[str, Any]:
    tun = load().get("game_tunnel") or {}
    if not isinstance(tun, dict):
        return dict(_DEFAULTS["game_tunnel"])
    return _normalize_game_tunnel(tun)


def debug_enabled() -> bool:
    dbg = load().get("debug") or {}
    if not isinstance(dbg, dict):
        return True
    return bool(dbg.get("enabled", True))


def as_flat() -> dict[str, Any]:
    """Flat uppercase map for Config Manager compatibility."""
    cfg = load()
    hook = cfg.get("discord_report_webhook") or {}
    cens = cfg.get("censorship") or {}
    mail = cfg.get("email_login") or {}
    sec = cfg.get("login_security") or {}
    return {
        "SHOW_STAFF_ROLE_TAGS": bool(cfg.get("show_staff_role_tags", True)),
        "STAFF_TAG_ADMIN": str(cfg.get("staff_tag_admin") or "[ADMIN]"),
        "STAFF_TAG_MOD": str(cfg.get("staff_tag_mod") or "[MOD]"),
        "DISCORD_REPORT_WEBHOOK_ENABLED": bool(hook.get("enabled", False)),
        "DISCORD_REPORT_WEBHOOK_URL": str(hook.get("url") or ""),
        "DISCORD_REPORT_WEBHOOK_USERNAME": str(
            hook.get("username") or "OverField Reports"
        ),
        "CENSORSHIP_ENABLED": bool(cens.get("enabled", False)),
        "CENSORSHIP_CHAT": bool(cens.get("chat", True)),
        "CENSORSHIP_NICKNAME": bool(cens.get("nickname", True)),
        "CENSORSHIP_BIO": bool(cens.get("bio", True)),
        "CENSORSHIP_MODE": str(cens.get("mode") or "block"),
        "EMAIL_LOGIN_ENABLED": bool(mail.get("enabled", False)),
        "EMAIL_LOGIN_AUTO_CREATE": bool(mail.get("auto_create_accounts", True)),
        "EMAIL_LOGIN_SMTP_HOST": str(mail.get("smtp_host") or ""),
        "EMAIL_LOGIN_SMTP_PORT": int(mail.get("smtp_port") or 587),
        "EMAIL_LOGIN_SMTP_USE_TLS": bool(mail.get("smtp_use_tls", True)),
        "EMAIL_LOGIN_SMTP_USER": str(mail.get("smtp_user") or ""),
        "EMAIL_LOGIN_SMTP_PASSWORD": str(mail.get("smtp_password") or ""),
        "EMAIL_LOGIN_FROM_EMAIL": str(mail.get("from_email") or ""),
        "EMAIL_LOGIN_FROM_NAME": str(mail.get("from_name") or "OverField"),
        "LOGIN_SSL_ENABLED": bool(sec.get("ssl_enabled", False)),
        "LOGIN_SSL_CERT_FILE": str(sec.get("ssl_cert_file") or "certs/login.crt"),
        "LOGIN_SSL_KEY_FILE": str(sec.get("ssl_key_file") or "certs/login.key"),
        "LOGIN_VERIFY_TOKEN": bool(sec.get("verify_token", True)),
        "LOGIN_MIN_PASSWORD_LENGTH": int(sec.get("min_password_length") or 8),
        "GAME_TUNNEL_ENABLED": bool((cfg.get("game_tunnel") or {}).get("enabled", False)),
        "GAME_TUNNEL_ENDPOINT": str(
            (cfg.get("game_tunnel") or {}).get("public_endpoint") or ""
        ),
        "GACHA_BANNER_ROTATE": bool((cfg.get("gacha") or {}).get("rotate_banners", False)),
        "GACHA_BALL_ROTATE": bool((cfg.get("gacha") or {}).get("rotate_balls", True)),
        "DEBUG_ENABLED": bool((cfg.get("debug") or {}).get("enabled", True)),
    }


def set_flat(name: str, value: Any) -> None:
    """Update one flat key and persist."""
    key = str(name or "").upper()
    if key not in FLAT_KEYS:
        raise KeyError(name)
    with _file_lock:
        cfg = load()
        hook = dict(cfg.get("discord_report_webhook") or {})
        cens = dict(cfg.get("censorship") or {})
        mail = dict(cfg.get("email_login") or {})
        sec = dict(cfg.get("login_security") or {})
        tun = dict(cfg.get("game_tunnel") or {})
        gacha = dict(cfg.get("gacha") or {})
        dbg = dict(cfg.get("debug") or {})
        if key == "SHOW_STAFF_ROLE_TAGS":
            cfg["show_staff_role_tags"] = bool(value)
        elif key == "STAFF_TAG_ADMIN":
            cfg["staff_tag_admin"] = str(value)
        elif key == "STAFF_TAG_MOD":
            cfg["staff_tag_mod"] = str(value)
        elif key == "DISCORD_REPORT_WEBHOOK_ENABLED":
            hook["enabled"] = bool(value)
        elif key == "DISCORD_REPORT_WEBHOOK_URL":
            hook["url"] = str(value)
        elif key == "DISCORD_REPORT_WEBHOOK_USERNAME":
            hook["username"] = str(value)
        elif key == "CENSORSHIP_ENABLED":
            cens["enabled"] = bool(value)
        elif key == "CENSORSHIP_CHAT":
            cens["chat"] = bool(value)
        elif key == "CENSORSHIP_NICKNAME":
            cens["nickname"] = bool(value)
        elif key == "CENSORSHIP_BIO":
            cens["bio"] = bool(value)
        elif key == "CENSORSHIP_MODE":
            mode = str(value or "block").lower()
            cens["mode"] = mode if mode in ("block", "replace") else "block"
        elif key == "EMAIL_LOGIN_ENABLED":
            mail["enabled"] = bool(value)
        elif key == "EMAIL_LOGIN_AUTO_CREATE":
            mail["auto_create_accounts"] = bool(value)
        elif key == "EMAIL_LOGIN_SMTP_HOST":
            mail["smtp_host"] = str(value)
        elif key == "EMAIL_LOGIN_SMTP_PORT":
            mail["smtp_port"] = int(value)
        elif key == "EMAIL_LOGIN_SMTP_USE_TLS":
            mail["smtp_use_tls"] = bool(value)
        elif key == "EMAIL_LOGIN_SMTP_USER":
            mail["smtp_user"] = str(value)
        elif key == "EMAIL_LOGIN_SMTP_PASSWORD":
            mail["smtp_password"] = str(value)
        elif key == "EMAIL_LOGIN_FROM_EMAIL":
            mail["from_email"] = str(value)
        elif key == "EMAIL_LOGIN_FROM_NAME":
            mail["from_name"] = str(value)
        elif key == "LOGIN_SSL_ENABLED":
            sec["ssl_enabled"] = bool(value)
        elif key == "LOGIN_SSL_CERT_FILE":
            sec["ssl_cert_file"] = str(value)
        elif key == "LOGIN_SSL_KEY_FILE":
            sec["ssl_key_file"] = str(value)
        elif key == "LOGIN_VERIFY_TOKEN":
            sec["verify_token"] = bool(value)
        elif key == "LOGIN_MIN_PASSWORD_LENGTH":
            sec["min_password_length"] = int(value)
        elif key == "GAME_TUNNEL_ENABLED":
            tun["enabled"] = bool(value)
        elif key == "GAME_TUNNEL_ENDPOINT":
            tun["public_endpoint"] = str(value or "").strip()
        elif key == "GACHA_BANNER_ROTATE":
            gacha["rotate_banners"] = bool(value)
        elif key == "GACHA_BALL_ROTATE":
            gacha["rotate_balls"] = bool(value)
        elif key == "DEBUG_ENABLED":
            dbg["enabled"] = bool(value)
        cfg["discord_report_webhook"] = hook
        cfg["censorship"] = cens
        cfg["email_login"] = mail
        cfg["login_security"] = sec
        cfg["game_tunnel"] = tun
        cfg["gacha"] = gacha
        cfg["debug"] = dbg
        save(cfg)
        if key == "DEBUG_ENABLED":
            from utils import debug_log

            debug_log.invalidate()
        if key in ("GAME_TUNNEL_ENABLED", "GAME_TUNNEL_ENDPOINT"):
            from utils import game_tunnel as game_tunnel_mod

            game_tunnel_mod.refresh_server_conf()

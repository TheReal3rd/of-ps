"""Admin / moderator roles for in-game chat commands.

Config file: admin.json next to config.py (or OF_ADMIN_CONFIG path).
Reload on each check so edits apply without restarting the server.

Roles (highest → lowest): admin > mod > player
- admins: listed in admin.json ``admins`` (host-controlled; not assignable in-game)
- mods: listed in admin.json ``mods`` (admins can add/remove via setrole)
- player: everyone else

Entries match by account name and/or account uuid only — never by in-game
nickname (player_name). Keys: ``username``, ``uuid`` (aliases: ``uid``,
``sdk_uid``). Bare strings = username; bare ints = uuid.
"""
from __future__ import annotations

import json
import logging
import os
import re
import tempfile
import threading
from pathlib import Path
from typing import Any, Optional

import utils.db as db

logger = logging.getLogger(__name__)

# Display-only staff tags appended for clients; never written to the DB.
_DEFAULT_TAG_RE = re.compile(
    r"^\s*\[(?:ADMIN|MOD)\]\s*|\s*\[(?:ADMIN|MOD)\]\s*$",
    re.IGNORECASE,
)

_DEFAULT_PATH = Path(__file__).resolve().parent.parent / "admin.json"
_file_lock = threading.RLock()

ROLE_PLAYER = "player"
ROLE_MOD = "mod"
ROLE_ADMIN = "admin"

_ROLE_RANK = {
    ROLE_PLAYER: 0,
    ROLE_MOD: 1,
    ROLE_ADMIN: 2,
}

# Minimum role required to run a chat command (console/panel bypasses this).
# Unknown commands default to admin. Regular players may only use gift (+ help).
_COMMAND_MIN_ROLE: dict[str, str] = {
    "help": ROLE_PLAYER,
    "gift": ROLE_PLAYER,
    "players": ROLE_MOD,
    "role": ROLE_MOD,
    "whoami": ROLE_MOD,
    "mods": ROLE_MOD,
    "kick": ROLE_MOD,
    "ban": ROLE_MOD,
    "unban": ROLE_MOD,
    "mute": ROLE_MOD,
    "unmute": ROLE_MOD,
    "tempban": ROLE_MOD,
    "find": ROLE_ADMIN,
    "finditem": ROLE_ADMIN,
    "item": ROLE_ADMIN,
    "search": ROLE_ADMIN,
    "give": ROLE_ADMIN,
    "mail": ROLE_ADMIN,
    "announce": ROLE_ADMIN,
    "banner": ROLE_ADMIN,
    "say": ROLE_ADMIN,
    "tp": ROLE_ADMIN,
    "tpd": ROLE_ADMIN,
    "time": ROLE_ADMIN,
    "firework": ROLE_ADMIN,
    "save": ROLE_ADMIN,
    "stop": ROLE_ADMIN,
    "link": ROLE_ADMIN,
    "minigame": ROLE_ADMIN,
    "mg": ROLE_ADMIN,
    "setrole": ROLE_ADMIN,
    "setmod": ROLE_ADMIN,
    "unsetmod": ROLE_ADMIN,
    "demote": ROLE_ADMIN,
}


def config_path() -> Path:
    override = os.environ.get("OF_ADMIN_CONFIG")
    return Path(override) if override else _DEFAULT_PATH


def ensure_file() -> bool:
    """Write admin.json with defaults when it is missing.

    Returns True if the file was created. Existing files are left untouched.
    """
    path = config_path()
    if path.is_file():
        return False
    try:
        save_config(
            {"enabled": True, "command_prefix": "/", "admins": [], "mods": []}
        )
        logger.info("Created default admin config at %s", path)
        return True
    except OSError as exc:
        logger.warning("Could not create admin config %s: %s", path, exc)
        return False


def load_config() -> dict[str, Any]:
    path = config_path()
    if not path.is_file():
        return {
            "enabled": True,
            "command_prefix": "/",
            "admins": [],
            "mods": [],
        }
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("admin.json root must be an object")
        data.setdefault("enabled", True)
        data.setdefault("command_prefix", "/")
        data.setdefault("admins", [])
        data.setdefault("mods", [])
        return data
    except Exception as exc:
        logger.warning("Failed to load admin config %s: %s", path, exc)
        return {
            "enabled": True,
            "command_prefix": "/",
            "admins": [],
            "mods": [],
        }


def save_config(data: dict[str, Any]) -> None:
    """Atomically write admin.json (entries keep username/uuid only)."""
    path = config_path()
    payload = {
        "enabled": bool(data.get("enabled", True)),
        "command_prefix": str(data.get("command_prefix") or "/"),
        "admins": [_normalize_entry(e) for e in (data.get("admins") or [])],
        "mods": [_normalize_entry(e) for e in (data.get("mods") or [])],
    }
    text = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
    with _file_lock:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            dir=str(path.parent), prefix=".admin.", suffix=".tmp"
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


def command_prefix() -> str:
    prefix = str(load_config().get("command_prefix") or "/")
    return prefix if prefix else "/"


def _username_for_player(player_id: int) -> str:
    """Login account name from users table (not the in-game nickname)."""
    try:
        cur = db.db.execute("SELECT username FROM users WHERE id = ?", (player_id,))
        row = cur.fetchone()
        return str(row[0]) if row and row[0] else ""
    except Exception:
        return ""


def _uuid_for_player(player_id: int) -> str:
    """Account uuid/uid — users.id (same as login sdk_uid / player_id here)."""
    try:
        cur = db.db.execute("SELECT id FROM users WHERE id = ?", (player_id,))
        row = cur.fetchone()
        if row and row[0] is not None:
            return str(row[0])
    except Exception:
        pass
    return str(int(player_id or 0)) if player_id else ""


def _entry_uuid(entry: dict[str, Any]) -> str:
    for key in ("uuid", "uid", "sdk_uid"):
        val = entry.get(key)
        if val is not None and str(val).strip() != "":
            return str(val).strip()
    return ""


def _normalize_entry(entry: Any) -> Any:
    """Keep username + uuid only (drop nickname, player_id, note, etc.)."""
    if not isinstance(entry, dict):
        return entry
    out: dict[str, Any] = {}
    uuid = _entry_uuid(entry)
    if not uuid and entry.get("player_id") is not None:
        # Migrate legacy player_id → uuid on save.
        try:
            uuid = str(int(entry.get("player_id")))
        except Exception:
            uuid = str(entry.get("player_id")).strip()
    if uuid:
        out["uuid"] = uuid
    username = entry.get("username")
    if username:
        out["username"] = str(username)
    return out if out else entry


def _entry_matches(entry: Any, username: str, uuid: str) -> bool:
    """Match account username and/or uuid only (never nickname)."""
    uname = (username or "").strip()
    uid = (uuid or "").strip()

    if not isinstance(entry, dict):
        # Bare int → uuid; bare string → username.
        try:
            return uid != "" and str(int(entry)) == uid
        except Exception:
            return bool(str(entry)) and uname.lower() == str(entry).lower()

    euuid = _entry_uuid(entry)
    if euuid and uid and euuid == uid:
        return True

    euser = entry.get("username")
    if euser and uname and str(euser).lower() == uname.lower():
        return True

    return False


def _in_list(entries: list, username: str, uuid: str) -> bool:
    for entry in entries or []:
        if _entry_matches(entry, username, uuid):
            return True
    return False


def role_rank(role: str) -> int:
    return _ROLE_RANK.get(str(role or ROLE_PLAYER).lower(), 0)


def role_at_least(have: str, need: str) -> bool:
    return role_rank(have) >= role_rank(need)


def get_role_for_player(
    player_id: int,
    *,
    username: str = "",
    uuid: str = "",
    player_name: str = "",  # ignored; kept for call-site compatibility
) -> str:
    """Resolve role for a player id (offline-safe)."""
    del player_name  # nicknames are never used for role matching
    cfg = load_config()
    if not cfg.get("enabled", True):
        return ROLE_PLAYER
    pid = int(player_id or 0)
    if not username:
        username = _username_for_player(pid)
    if not uuid:
        uuid = _uuid_for_player(pid)
    if _in_list(cfg.get("admins") or [], username, uuid):
        return ROLE_ADMIN
    if _in_list(cfg.get("mods") or [], username, uuid):
        return ROLE_MOD
    return ROLE_PLAYER


def get_role(session) -> str:
    if session is None:
        return ROLE_ADMIN  # console / control panel
    pid = int(getattr(session, "player_id", 0) or 0)
    return get_role_for_player(
        pid,
        username=_username_for_player(pid),
        uuid=_uuid_for_player(pid),
    )


def is_admin(session) -> bool:
    """True if session is an admin (backward-compatible)."""
    return get_role(session) == ROLE_ADMIN


def is_mod(session) -> bool:
    return role_at_least(get_role(session), ROLE_MOD)


def min_role_for_command(cmd_name: str) -> str:
    key = str(cmd_name or "").strip().lower()
    return _COMMAND_MIN_ROLE.get(key, ROLE_ADMIN)


def can_run_command(session, cmd_name: str) -> bool:
    """Console (session is None) may run anything; chat uses role gate."""
    if session is None:
        return True
    return role_at_least(get_role(session), min_role_for_command(cmd_name))


def can_moderate(actor_role: str, target_role: str) -> bool:
    """Actor may only act on strictly lower roles."""
    return role_rank(actor_role) > role_rank(target_role)


def list_mods() -> list[dict[str, Any]]:
    out = []
    for entry in load_config().get("mods") or []:
        if isinstance(entry, dict):
            out.append(_normalize_entry(entry))
        else:
            try:
                out.append({"uuid": str(int(entry))})
            except Exception:
                out.append({"username": str(entry)})
    return out


def set_mod(player_id: int) -> str:
    """Add player as moderator (stores username + uuid only)."""
    pid = int(player_id)
    if get_role_for_player(pid) == ROLE_ADMIN:
        return f"Player {pid} is an admin (manage via admin.json)."
    username = _username_for_player(pid)
    uuid = _uuid_for_player(pid)
    if not username and not uuid:
        return f"No account found for player_id {pid}."
    with _file_lock:
        cfg = load_config()
        mods = list(cfg.get("mods") or [])
        mods = [e for e in mods if not _entry_matches(e, username, uuid)]
        entry: dict[str, Any] = {}
        if uuid:
            entry["uuid"] = uuid
        if username:
            entry["username"] = username
        mods.append(entry)
        cfg["mods"] = mods
        save_config(cfg)
    refresh_online_display_name(pid)
    label = username or uuid
    return f"Account {label} (uuid={uuid}) is now a moderator."


def unset_mod(player_id: int) -> str:
    pid = int(player_id)
    username = _username_for_player(pid)
    uuid = _uuid_for_player(pid)
    with _file_lock:
        cfg = load_config()
        mods = list(cfg.get("mods") or [])
        kept = [e for e in mods if not _entry_matches(e, username, uuid)]
        if len(kept) == len(mods):
            return f"Player {pid} is not a moderator."
        cfg["mods"] = kept
        save_config(cfg)
    refresh_online_display_name(pid)
    return f"Account {username or uuid} is no longer a moderator."


def actor_id(session) -> int:
    if session is None:
        return 0
    return int(getattr(session, "player_id", 0) or 0)


def strip_role_tag(name: str) -> str:
    """Remove leading/trailing staff tags from a display name."""
    from utils import server_options

    text = str(name or "")
    custom = [
        server_options.staff_tag_admin(),
        server_options.staff_tag_mod(),
    ]
    prev = None
    while prev != text:
        prev = text
        text = _DEFAULT_TAG_RE.sub("", text).strip()
        for tag in custom:
            if not tag:
                continue
            if text.endswith(tag):
                text = text[: -len(tag)].rstrip()
            if text.startswith(tag):
                text = text[len(tag) :].lstrip()
    return text


def display_name(
    name: str,
    player_id: int = 0,
    *,
    role: Optional[str] = None,
    username: str = "",
    uuid: str = "",
) -> str:
    """Append staff tags for *other* clients when enabled in server_options.json."""
    from utils import server_options

    base = strip_role_tag(name)
    if not server_options.show_staff_role_tags():
        return base
    resolved = role
    if resolved is None:
        resolved = get_role_for_player(
            int(player_id or 0),
            username=username,
            uuid=uuid,
        )
    admin_tag = server_options.staff_tag_admin()
    mod_tag = server_options.staff_tag_mod()
    if resolved == ROLE_ADMIN and admin_tag:
        return f"{base} {admin_tag}".strip() if base else admin_tag
    if resolved == ROLE_MOD and mod_tag:
        return f"{base} {mod_tag}".strip() if base else mod_tag
    return base


def display_name_for_viewer(
    name: str,
    subject_player_id: int,
    viewer_player_id: int,
) -> str:
    """Tag staff names only when the viewer is someone else."""
    if int(subject_player_id or 0) == int(viewer_player_id or 0):
        return strip_role_tag(name)
    return display_name(name, subject_player_id)


def decorate_scene_notice_for_viewer(notice, viewer_player_id: int):
    """Mutate a ServerSceneSyncDataNotice copy so staff tags are viewer-relative."""
    viewer = int(viewer_player_id or 0)
    for data in getattr(notice, "data", ()) or ():
        subject = int(getattr(data, "player_id", 0) or 0)
        for sd in getattr(data, "server_data", ()) or ():
            player = getattr(sd, "player", None)
            if player is None or not getattr(player, "player_id", 0):
                continue
            pid = int(getattr(player, "player_id", 0) or subject or 0)
            raw = strip_role_tag(str(getattr(player, "player_name", "") or ""))
            player.player_name = display_name_for_viewer(raw, pid, viewer)


def refresh_online_display_name(player_id: int) -> int:
    """Push a nickname sync so other clients refresh staff tags after setrole."""
    try:
        from server.scene_data import get_session, up_scene_action
        from proto.net_pb2 import (
            ServerSceneSyncDataNotice,
            StatusCode,
            SceneActionType,
        )
    except Exception:
        return 0
    n = 0
    pid = int(player_id)
    for session in list(get_session()):
        if int(getattr(session, "player_id", 0) or 0) != pid:
            continue
        try:
            row = db.get_players_info(pid, "player_name")
            raw = strip_role_tag(str((row[0] if row else "") or ""))
        except Exception:
            raw = strip_role_tag(str(getattr(session, "player_name", "") or ""))
        session.player_name = raw
        scene_player = getattr(session, "scene_player", None)
        if scene_player is not None and hasattr(scene_player, "player_name"):
            scene_player.player_name = raw
        try:
            notice = ServerSceneSyncDataNotice()
            notice.status = StatusCode.StatusCode_OK
            data_entry = notice.data.add()
            data_entry.player_id = pid
            server_data_entry = data_entry.server_data.add()
            server_data_entry.action_type = (
                SceneActionType.SceneActionType_UPDATE_NICKNAME
            )
            server_data_entry.player.CopyFrom(session.scene_player)
            up_scene_action(session.scene_id, session.channel_id, notice)
        except Exception:
            logger.exception("Failed to refresh display name for %s", pid)
        n += 1
    return n

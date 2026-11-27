"""In-game chat → console command bridge (role-gated).

Chat commands always target the player who typed them (recipient = executor),
except moderation commands that take an explicit player id.
"""
from __future__ import annotations

import logging
import time
from typing import Optional

from network.msg_id import MsgId
from proto.net_pb2 import ChatChannelType, ChatMsgNotice, StatusCode
import utils.admin as admin
import utils.cmd_exec as cmd_exec

logger = logging.getLogger(__name__)

_HELP_PLAYER = (
    "Commands:\n"
    "/gift <player_id> <item_id|name> [num]\n"
    "/help\n"
    "\n"
    "Gift crafting materials or gold coin only.\n"
    "Example: /gift 1000002 gold 500"
)

_HELP_STAFF = (
    "Commands:\n"
    "/give <item_id|name> [num]\n"
    "/give all\n"
    "/find <name_or_id>\n"
    "/search <name>\n"
    "/mail [item [num] ...] | <title> | <message>\n"
    "/mail all [item [num] ...] | <title> | <message>\n"
    "/announce <message>   (/banner /say)\n"
    "/tp <scene_id> [channel]\n"
    "/tpd <dungeon_id>\n"
    "/repairminigame\n"
    "/time <1-86400>\n"
    "/firework <id> [dur] [start]\n"
    "/players\n"
    "/save\n"
    "/kick me|<player_id>\n"
    "/ban <player_id> [duration] [reason...]\n"
    "/unban <player_id>\n"
    "/mute <player_id> [duration] [reason...]\n"
    "/unmute <player_id>\n"
    "/setrole <player_id> <mod|player>\n"
    "/setmod <player_id>\n"
    "/unsetmod <player_id>\n"
    "/role [player_id]\n"
    "/mods\n"
    "/whoami\n"
    "/gift <player_id> <item> [num]\n"
    "/help\n"
    "\n"
    "Roles: admin > mod > player. Duration: 30s 5m 2h 1d 1w"
)

# Player/account ids on of-ps start at 1000000; scene/item ids are smaller.
_PLAYER_ID_MIN = 1000000


def _looks_like_player_id(token: str) -> bool:
    return token.lstrip("+-").isdigit() and int(token) >= _PLAYER_ID_MIN


def _strip_optional_self_selector(args: list[str]) -> list[str]:
    """Drop me/self/<player_id>/leading 'all' player-target so remaining args are the payload."""
    if not args:
        return args
    head = args[0].lower()
    if head in ("me", "self"):
        return args[1:]
    if _looks_like_player_id(args[0]):
        return args[1:]
    # /give all → all items to self; /give all all → all items to self
    if head == "all" and (len(args) == 1 or args[1].lower() == "all"):
        return ["all"] if len(args) == 1 else args[1:]
    return args


def adapt_chat_command(session, raw: str) -> Optional[str]:
    """
    Turn a chat line into a console command string.
    Recipient is always ``me`` (resolved via the executing session).
    Returns None if this is not a command.
    """
    prefix = admin.command_prefix()
    text = raw.strip()
    if not text.startswith(prefix):
        return None
    body = text[len(prefix) :].strip()
    if not body:
        return "help"

    parts = [p for p in body.split() if p]
    cmd = parts[0].lower()
    args = parts[1:]

    if cmd in ("help", "?"):
        return "help"

    if cmd == "give":
        args = _strip_optional_self_selector(args)
        if not args:
            return "give"
        return " ".join(["give", "me", *args])

    if cmd in ("find", "finditem", "item"):
        if not args:
            return "find"
        return " ".join(["find", *args])

    if cmd == "search":
        if not args:
            return "search"
        return " ".join(["search", *args])

    if cmd == "mail":
        # /mail all ... keeps explicit all; otherwise default target is me.
        if args and args[0].lower() == "all":
            return " ".join(["mail", *args])
        if args and (_looks_like_player_id(args[0]) or args[0].lower() in ("me", "self")):
            return " ".join(["mail", *args])
        return " ".join(["mail", "me", *args])

    if cmd in ("announce", "banner", "say"):
        return " ".join([cmd, *args])

    if cmd == "tp":
        args = _strip_optional_self_selector(args)
        if not args:
            return "tp"
        return " ".join(["tp", "me", *args])

    if cmd == "tpd":
        args = _strip_optional_self_selector(args)
        if not args:
            return "tpd"
        return " ".join(["tpd", "me", *args])

    if cmd == "kick":
        # From chat, kick only yourself unless an explicit other id remains.
        if not args or args[0].lower() in ("me", "self"):
            return "kick me"
        if _looks_like_player_id(args[0]) or args[0].lower() == "all":
            return " ".join(["kick", *args])
        return "kick me"

    if cmd == "gift":
        if not args:
            return "gift"
        return " ".join(["gift", *args])

    if cmd in (
        "ban",
        "tempban",
        "unban",
        "mute",
        "unmute",
        "setrole",
        "setmod",
        "unsetmod",
        "demote",
        "role",
        "whoami",
        "mods",
    ):
        return " ".join([cmd, *args])

    if cmd in ("time", "firework", "players", "link", "save", "stop"):
        return " ".join([cmd, *args])

    if cmd in ("minigame", "mg"):
        # TODO(minigame): commands kept but feature is disabled server-side.
        return "minigame disabled"

    if cmd in ("repairminigame", "fixmg"):
        return "repairminigame me"

    return " ".join([cmd, *args])


def notify_player(session, text: str) -> None:
    """Send a chat notice only to this player (world channel so the UI shows it)."""
    notice = ChatMsgNotice()
    notice.status = StatusCode.StatusCode_OK
    notice.type = ChatChannelType.ChatChannel_Default
    notice.msg.player_id = int(getattr(session, "player_id", 0) or 0)
    notice.msg.head = int(getattr(session, "avatar_id", 0) or 0)
    notice.msg.badge = int(getattr(session, "badge_id", 0) or 0)
    notice.msg.name = "[Admin]"
    notice.msg.text = text
    notice.msg.expression = 0
    notice.msg.send_time = int(time.time() * 1000)
    notice.msg.avatar_frame = 0
    try:
        session.send(MsgId.ChatMsgNotice, notice, 0)
    except Exception as exc:
        logger.warning("Failed to send admin chat notice: %s", exc)


def try_handle_chat_command(session, text: str) -> bool:
    """
    If text is a command, gate on role, execute, and return True (do not broadcast).
    Non-commands return False.
    """
    cleaned = (
        (text or "")
        .replace("\uFF0F", "/")
        .replace("\u2215", "/")
        .replace("\u00A0", " ")
        .strip()
    )
    adapted = adapt_chat_command(session, cleaned)
    if adapted is None:
        return False

    cmd_name = adapted.split()[0].lower() if adapted.strip() else "help"
    role = admin.get_role(session)
    logger.info(
        "Chat command from %s(%s): %r -> %r (role=%s)",
        getattr(session, "player_name", ""),
        getattr(session, "player_id", 0),
        cleaned,
        adapted,
        role,
    )

    if not admin.can_run_command(session, cmd_name):
        need = admin.min_role_for_command(cmd_name)
        notify_player(
            session,
            f"Permission denied: need {need}+ (you are {role}).",
        )
        return True

    if adapted == "help" or adapted.startswith("help "):
        if admin.role_at_least(role, admin.ROLE_MOD):
            notify_player(session, _HELP_STAFF)
        else:
            notify_player(session, _HELP_PLAYER)
        return True

    try:
        # Always pass the chat sender so "me" resolves to this session.
        result = cmd_exec.cmd_exec(adapted, actor=session)
    except Exception as exc:
        logger.exception("Chat command failed: %s", adapted)
        notify_player(session, f"Error: {exc}")
        return True
    notify_player(session, result or f"OK: {adapted}")
    return True

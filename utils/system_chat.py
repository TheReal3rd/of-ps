"""Push short server notices into the in-game System chat channel."""

from __future__ import annotations

import logging
import time

from network.msg_id import MsgId
from proto.net_pb2 import ChatChannelType, ChatMsgNotice, StatusCode

logger = logging.getLogger(__name__)

_MAX_TEXT = 220


def notify_system(session, text: str, *, name: str = "[Server]") -> None:
    """Send a one-off System-channel chat line to this player only."""
    if session is None:
        return
    msg = (text or "").strip()
    if not msg:
        return
    if len(msg) > _MAX_TEXT:
        msg = msg[: _MAX_TEXT - 1] + "…"

    notice = ChatMsgNotice()
    notice.status = StatusCode.StatusCode_OK
    notice.type = ChatChannelType.ChatChannel_System
    notice.msg.player_id = 0
    notice.msg.head = 0
    notice.msg.badge = 0
    notice.msg.name = name
    notice.msg.text = msg
    notice.msg.expression = 0
    notice.msg.send_time = int(time.time() * 1000)
    notice.msg.avatar_frame = 0
    try:
        session.send(MsgId.ChatMsgNotice, notice, 0)
    except Exception as exc:
        logger.debug("system chat notify failed: %s", exc)


def notify_staff(text: str, *, name: str = "[Report]") -> int:
    """Send a System chat line to every online mod and admin. Returns count."""
    try:
        from server.scene_data import get_session
        from utils import admin as admin_util
    except Exception:
        logger.exception("staff notify imports failed")
        return 0

    msg = (text or "").strip()
    if not msg:
        return 0

    n = 0
    for session in list(get_session()):
        try:
            if not admin_util.is_mod(session):
                continue
            notify_system(session, msg, name=name)
            n += 1
        except Exception:
            logger.debug(
                "staff system notify failed for %s",
                getattr(session, "player_id", None),
                exc_info=True,
            )
    return n


def notify_handler_error(session, area: str, exc: BaseException) -> None:
    """Report which packet/handler area failed (exception summary only)."""
    area_name = (area or "unknown").strip() or "unknown"
    if area_name.endswith("Req"):
        area_name = area_name[:-3]
    detail = str(exc).strip() or type(exc).__name__
    # Prefer a compact "Area: Reason" line for the System chat pane.
    notify_system(
        session,
        f"[Error] {area_name}: {type(exc).__name__}: {detail}",
    )

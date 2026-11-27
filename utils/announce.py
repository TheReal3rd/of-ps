"""Scrolling banner / maintenance announcements via GmNotice."""

from __future__ import annotations

import logging

from network.msg_id import MsgId
from proto.net_pb2 import (
    GmNotice,
    LanguageType,
    RollNoticeType,
    StatusCode,
)
from server.scene_data import get_session

logger = logging.getLogger(__name__)

_LANG_KEYS = (
    LanguageType.LanguageType_EN,
    LanguageType.LanguageType_TC,
    LanguageType.LanguageType_JPN,
    LanguageType.LanguageType_KO,
    LanguageType.LanguageType_CN,
)


def broadcast_banner(text: str, *, fireworks: bool = False) -> int:
    """Push a scrolling GmNotice to every online player. Returns recipient count."""
    text = (text or "").strip()
    if not text:
        return 0

    notice = GmNotice()
    notice.status = StatusCode.StatusCode_OK
    notice.notice.append(text)
    ctx = notice.global_notice.add()
    ctx.text_type = (
        RollNoticeType.RollNoticeType_Fireworks
        if fireworks
        else RollNoticeType.RollNoticeType_None
    )
    for lang in _LANG_KEYS:
        ctx.context[int(lang)] = text

    sent = 0
    for session in get_session():
        try:
            session.send(MsgId.GmNotice, notice, 0)
            sent += 1
        except Exception:
            logger.exception(
                "GmNotice failed for %s", getattr(session, "player_id", None)
            )
    return sent

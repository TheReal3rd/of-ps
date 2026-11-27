"""Forward in-game player reports to Discord (optional webhook)."""
from __future__ import annotations

import json
import logging
import threading
import time
import urllib.error
import urllib.request
from typing import Any, Optional

from proto.net_pb2 import ChatChannelType, ReportStatus
from utils import server_options

logger = logging.getLogger(__name__)


def _enum_name(enum_cls, value: int, fallback: str = "") -> str:
    try:
        return enum_cls.Name(int(value))
    except Exception:
        return fallback or str(value)


def _truncate(text: str, limit: int = 900) -> str:
    text = str(text or "")
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)] + "…"


def webhook_configured() -> bool:
    hook = server_options.discord_report_webhook()
    return bool(hook.get("enabled")) and str(hook.get("url") or "").startswith("http")


def build_discord_payload(
    *,
    reporter_id: int,
    reporter_name: str,
    report_status: int,
    chat_channel: int,
    reported_player_id: int,
    reported_role_name: str,
    reported_role_level: int,
    reason: str,
    chat_content: str,
    code: int,
) -> dict[str, Any]:
    status_name = _enum_name(ReportStatus, report_status, f"status_{report_status}")
    channel_name = _enum_name(ChatChannelType, chat_channel, f"channel_{chat_channel}")
    fields = [
        {"name": "Reporter", "value": f"{reporter_name or '?'} (`{reporter_id}`)", "inline": True},
        {
            "name": "Reported",
            "value": f"{reported_role_name or '?'} (`{reported_player_id}`) Lv{reported_role_level}",
            "inline": True,
        },
        {"name": "Category", "value": status_name, "inline": True},
        {"name": "Chat channel", "value": channel_name, "inline": True},
        {"name": "Code", "value": str(code), "inline": True},
    ]
    if reason:
        fields.append({"name": "Reason", "value": _truncate(reason), "inline": False})
    if chat_content:
        fields.append(
            {"name": "Chat content", "value": _truncate(chat_content), "inline": False}
        )
    hook = server_options.discord_report_webhook()
    return {
        "username": str(hook.get("username") or "OverField Reports"),
        "embeds": [
            {
                "title": "Player report",
                "color": 15158332,  # red-ish
                "fields": fields,
                "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            }
        ],
    }


def _post_json(url: str, payload: dict[str, Any], timeout: float = 8.0) -> None:
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={
            "Content-Type": "application/json",
            "User-Agent": "of-ps-report-webhook/1.0",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        resp.read()


def format_staff_chat_lines(
    *,
    reporter_id: int,
    reporter_name: str = "",
    report_status: int = 0,
    reported_player_id: int = 0,
    reported_role_name: str = "",
    reported_role_level: int = 0,
    reason: str = "",
    chat_content: str = "",
) -> list[str]:
    """Compact System-chat lines for online mods/admins."""
    status_name = _enum_name(ReportStatus, report_status, f"status_{report_status}")
    reporter = f"{reporter_name or '?'}({reporter_id})"
    reported = (
        f"{reported_role_name or '?'}({reported_player_id})"
        f" Lv{int(reported_role_level or 0)}"
    )
    lines = [
        f"Report [{status_name}] {reporter} → {reported}",
    ]
    if reason:
        lines.append(f"Reason: {_truncate(reason, 180)}")
    if chat_content:
        lines.append(f"Chat: {_truncate(chat_content, 180)}")
    return lines


def notify_staff_console(
    *,
    reporter_id: int,
    reporter_name: str = "",
    report_status: int = 0,
    reported_player_id: int = 0,
    reported_role_name: str = "",
    reported_role_level: int = 0,
    reason: str = "",
    chat_content: str = "",
) -> int:
    """Push report lines to System chat for all online mods/admins."""
    from utils import system_chat

    lines = format_staff_chat_lines(
        reporter_id=reporter_id,
        reporter_name=reporter_name,
        report_status=report_status,
        reported_player_id=reported_player_id,
        reported_role_name=reported_role_name,
        reported_role_level=reported_role_level,
        reason=reason,
        chat_content=chat_content,
    )
    # Also echo to the server process console for operators watching logs.
    for line in lines:
        logger.warning("[STAFF REPORT] %s", line)

    notified = 0
    for line in lines:
        notified = max(notified, system_chat.notify_staff(line, name="[Report]"))
    return notified


def post_player_report_async(
    *,
    reporter_id: int,
    reporter_name: str = "",
    report_status: int = 0,
    chat_channel: int = 0,
    reported_player_id: int = 0,
    reported_role_name: str = "",
    reported_role_level: int = 0,
    reason: str = "",
    chat_content: str = "",
    code: int = 0,
) -> bool:
    """Queue a Discord webhook post. Returns False if webhook is disabled."""
    if not webhook_configured():
        return False
    url = str(server_options.discord_report_webhook().get("url") or "").strip()
    payload = build_discord_payload(
        reporter_id=reporter_id,
        reporter_name=reporter_name,
        report_status=report_status,
        chat_channel=chat_channel,
        reported_player_id=reported_player_id,
        reported_role_name=reported_role_name,
        reported_role_level=reported_role_level,
        reason=reason,
        chat_content=chat_content,
        code=code,
    )

    def _run() -> None:
        try:
            _post_json(url, payload)
            logger.info(
                "Discord report webhook ok reporter=%s reported=%s status=%s",
                reporter_id,
                reported_player_id,
                report_status,
            )
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", errors="replace")[:300]
            except Exception:
                pass
            logger.warning(
                "Discord report webhook HTTP %s: %s", exc.code, detail or exc
            )
        except Exception:
            logger.exception("Discord report webhook failed")

    threading.Thread(
        target=_run, name="discord-report-webhook", daemon=True
    ).start()
    return True

from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId
import logging

from proto.net_pb2 import ReportReq, ReportRsp, StatusCode
from utils import report_webhook

logger = logging.getLogger(__name__)


@packet_handler(MsgId.ReportReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = ReportReq()
        req.ParseFromString(data)

        reporter_id = int(getattr(session, "player_id", 0) or 0)
        reporter_name = str(getattr(session, "player_name", "") or "")

        logger.info(
            "玩家举报 reporter=%s(%s) report_status=%s chat_channel=%s "
            "reported_player_id=%s reported_role_name=%s reported_role_level=%s "
            "reason=%s chat_content=%s code=%s",
            reporter_id,
            reporter_name,
            req.report_status,
            req.chat_channel,
            req.reported_player_id,
            req.reported_role_name,
            req.reported_role_level,
            req.reason,
            req.chat_content,
            req.code,
        )

        report_kwargs = dict(
            reporter_id=reporter_id,
            reporter_name=reporter_name,
            report_status=int(req.report_status),
            reported_player_id=int(req.reported_player_id),
            reported_role_name=str(req.reported_role_name or ""),
            reported_role_level=int(req.reported_role_level or 0),
            reason=str(req.reason or ""),
            chat_content=str(req.chat_content or ""),
        )

        try:
            staff_n = report_webhook.notify_staff_console(**report_kwargs)
            logger.info("Report pushed to %s online staff System chat(s)", staff_n)
        except Exception:
            logger.exception("Failed to notify staff of player report")

        try:
            report_webhook.post_player_report_async(
                chat_channel=int(req.chat_channel),
                code=int(req.code or 0),
                **report_kwargs,
            )
        except Exception:
            logger.exception("Failed to queue Discord report webhook")

        rsp = ReportRsp()
        rsp.status = StatusCode.StatusCode_OK
        session.send(MsgId.ReportRsp, rsp, packet_id)  # 2170,2171

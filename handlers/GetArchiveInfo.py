from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId

from proto.net_pb2 import GetArchiveInfoReq, GetArchiveInfoRsp, StatusCode

import utils.db as db
from utils import unlock_tips


def _as_text(stored):
    if stored is None:
        return None
    if isinstance(stored, bytes):
        try:
            return stored.decode("utf-8")
        except UnicodeDecodeError:
            return stored.decode("utf-8", "replace")
    return str(stored)


@packet_handler(MsgId.GetArchiveInfoReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = GetArchiveInfoReq()
        req.ParseFromString(data)

        rsp = GetArchiveInfoRsp()
        rsp.status = StatusCode.StatusCode_OK
        rsp.key = req.key
        stored = db.get_kv(session.player_id, "archive", req.key)
        value = _as_text(stored)
        if value is None:
            # Already-owned feature unlock tips: treat as confirmed so login
            # does not re-queue every is_show_tips panel.
            if unlock_tips.should_suppress_tip(session.player_id, req.key):
                value = unlock_tips.SHOWN_VALUE
                db.set_kv(session.player_id, "archive", req.key, value)
                unlock_tips.mark_confirmed(session.player_id, req.key)
            elif req.key.startswith("引导图片_") and db.get_unlock_functions(
                session.player_id
            ):
                # Past tutorial: don't re-play beginner guide overlays on login.
                value = unlock_tips.SHOWN_VALUE
                db.set_kv(session.player_id, "archive", req.key, value)
            elif req.key == "BlessingTreeTutotal":
                value = "1"
        if value is not None:
            rsp.value = value
        session.send(MsgId.GetArchiveInfoRsp, rsp, packet_id)  # 1213,1214

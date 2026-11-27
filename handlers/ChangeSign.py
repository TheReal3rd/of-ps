from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId

from proto.net_pb2 import ChangeSignReq, ChangeSignRsp, StatusCode

import utils.db as db


@packet_handler(MsgId.ChangeSignReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = ChangeSignReq()
        req.ParseFromString(data)

        rsp = ChangeSignRsp()
        sign = req.sign or ""
        try:
            from utils import text_censor

            allowed, sign, _ = text_censor.check_text(sign, channel="bio")
            if not allowed:
                rsp.status = StatusCode.StatusCode_BAD_WORD
                session.send(MsgId.ChangeSignRsp, rsp, packet_id)
                return
        except Exception:
            sign = req.sign or ""

        rsp.status = StatusCode.StatusCode_OK
        rsp.sign = sign
        db.set_players_info(session.player_id, "sign", sign)

        session.send(MsgId.ChangeSignRsp, rsp, packet_id)  # 修改签名 1526 1527

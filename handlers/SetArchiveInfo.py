from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId

from proto.net_pb2 import SetArchiveInfoReq, SetArchiveInfoRsp, StatusCode

import utils.db as db
from utils import unlock_tips


@packet_handler(MsgId.SetArchiveInfoReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = SetArchiveInfoReq()
        req.ParseFromString(data)

        # 档案键值持久化于 kv ns=archive(GetArchiveInfo 读同一处)
        value = req.value if req.value is not None else ""
        db.set_kv(session.player_id, "archive", req.key, value)
        unlock_tips.mark_confirmed(session.player_id, req.key, value)

        rsp = SetArchiveInfoRsp()
        rsp.status = StatusCode.StatusCode_OK
        rsp.key = req.key
        rsp.value = value
        session.send(MsgId.SetArchiveInfoRsp, rsp, packet_id)  # 1211,1212

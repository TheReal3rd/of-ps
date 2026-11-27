from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId
from proto.net_pb2 import WorldLevelAchieveListRsp, StatusCode
from utils.res_loader import res
import utils.db as db


@packet_handler(MsgId.WorldLevelAchieveListReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        rsp = WorldLevelAchieveListRsp()
        rsp.status = StatusCode.StatusCode_OK

        ids = [
            i.get("achieve_i_d")
            for dat in res["Level"]["world_level"]["datas"]
            for i in dat.get("world_level_info") or ()
            if i.get("achieve_i_d") is not None
        ]
        blobs = db.get_achieves(session.player_id, ids)
        for a_id in ids:
            tmp = rsp.achieves.add()
            achieve_b = blobs.get(a_id)
            if achieve_b:
                tmp.ParseFromString(achieve_b)  # 真实进度(achieve_id/count)
            else:
                tmp.achieve_id = a_id  # 无记录, count 默认 0

        session.send(MsgId.WorldLevelAchieveListRsp, rsp, packet_id)  # 1523,1524

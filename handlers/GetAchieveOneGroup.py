from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId


from proto.net_pb2 import (
    GetAchieveOneGroupRsp,
    GetAchieveOneGroupReq,
    Achieve,
    StatusCode,
)
import utils.db as db
from utils import achieve_track
from utils.res_loader import res


@packet_handler(MsgId.GetAchieveOneGroupReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = GetAchieveOneGroupReq()
        req.ParseFromString(data)

        rsp = GetAchieveOneGroupRsp()
        rsp.status = StatusCode.StatusCode_OK
        info = rsp.current_group_achieve_info
        info.group_id = req.group_id
        # 组奖励领取状态(与 GetAchieveGroupAward 同存储)
        rsp.is_reward = req.group_id in {
            int(k) for k in db.get_claimed(session.player_id, "achieve_group")
        }
        group = next(
            (
                row
                for row in res["AchieveQuest"]["achieve_quest_group"]["datas"]
                if row.get("i_d") == req.group_id
            ),
            None,
        )
        if group:
            achieve_ids = [
                info_row["achieve_condition_i_d"]
                for info_row in group.get("achieve_quest_group_info") or ()
                if isinstance(info_row, dict) and info_row.get("achieve_condition_i_d")
            ]
            achieve_track.sync_scoped_progress(session, achieve_ids)
            claimed = {
                int(k) for k in db.get_claimed(session.player_id, "achieve_one")
            }
            for achieve_id in achieve_ids:
                if achieve_id in claimed:
                    info.rewarded_achieve_id_lst.append(achieve_id)

                achieve = db.get_achieve(session.player_id, achieve_id)
                if achieve:
                    tmp = Achieve()
                    tmp.ParseFromString(achieve)
                    if tmp.count > 0:
                        lst = info.achieve_lst.add()
                        lst.ParseFromString(achieve)

                # Dates come from ach f:{id} timestamps (not the legacy flag=1).
                ts = achieve_track.finish_time_of(session.player_id, achieve_id)
                if ts or achieve_track.is_finished(session.player_id, achieve_id):
                    fin = info.finish_achieve_lst.add()
                    fin.achieve_id = achieve_id
                    fin.finish_time = ts

        session.send(MsgId.GetAchieveOneGroupRsp, rsp, packet_id)  # 1761,1762, 成就

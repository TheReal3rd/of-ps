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

_GROUPS = None


def _groups():
    global _GROUPS
    if _GROUPS is None:
        _GROUPS = {
            row.get("i_d"): row
            for row in res["AchieveQuest"]["achieve_quest_group"]["datas"]
            if isinstance(row, dict) and row.get("i_d") is not None
        }
    return _GROUPS


def _finish_time(raw):
    if not raw:
        return 0
    try:
        ts = int(raw)
    except (TypeError, ValueError):
        return 0
    return ts if ts > 1_000_000_000 else 0


@packet_handler(MsgId.GetAchieveOneGroupReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = GetAchieveOneGroupReq()
        req.ParseFromString(data)

        # Once per player. Repeating this on every group rewrote progress and
        # made the client request the same groups again.
        achieve_track.ensure_scoped_sync(session)

        rsp = GetAchieveOneGroupRsp()
        rsp.status = StatusCode.StatusCode_OK
        info = rsp.current_group_achieve_info
        info.group_id = req.group_id
        # 组奖励领取状态(与 GetAchieveGroupAward 同存储)
        rsp.is_reward = req.group_id in {
            int(k) for k in db.get_claimed(session.player_id, "achieve_group")
        }
        group = _groups().get(req.group_id)
        if group:
            achieve_ids = [
                info_row["achieve_condition_i_d"]
                for info_row in group.get("achieve_quest_group_info") or ()
                if isinstance(info_row, dict) and info_row.get("achieve_condition_i_d")
            ]
            claimed = {
                int(k) for k in db.get_claimed(session.player_id, "achieve_one")
            }
            blobs = db.get_achieves(session.player_id, achieve_ids)
            finish_flags = db.get_kv_ns(session.player_id, "ach")
            for achieve_id in achieve_ids:
                if achieve_id in claimed:
                    info.rewarded_achieve_id_lst.append(achieve_id)

                achieve = blobs.get(achieve_id)
                if achieve:
                    tmp = Achieve()
                    tmp.ParseFromString(achieve)
                    if tmp.count > 0:
                        lst = info.achieve_lst.add()
                        lst.ParseFromString(achieve)

                # Dates come from ach f:{id} timestamps (not the legacy flag=1).
                raw = finish_flags.get(f"f:{achieve_id}")
                ts = _finish_time(raw)
                if ts or raw:
                    fin = info.finish_achieve_lst.add()
                    fin.achieve_id = achieve_id
                    fin.finish_time = ts

        session.send(MsgId.GetAchieveOneGroupRsp, rsp, packet_id)  # 1761,1762, 成就

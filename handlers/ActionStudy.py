from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId

from proto.net_pb2 import (
    ActionStudyReq,
    ActionStudyRsp,
    ActionStudyNotice,
    StatusCode,
)
from server.scene_data import get_session
from utils import action_unlock
from utils.res_loader import res


@packet_handler(MsgId.ActionStudyReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = ActionStudyReq()
        req.ParseFromString(data)

        rsp = ActionStudyRsp()
        action_id = int(req.action_id or 0)
        known = {
            int(a.get("i_d") or 0)
            for a in res.get("Action", {}).get("action_info", {}).get("datas") or ()
            if isinstance(a, dict)
        }
        if not action_id or (known and action_id not in known):
            rsp.status = StatusCode.StatusCode_CFG_NOT_FOUND
            session.send(MsgId.ActionStudyRsp, rsp, packet_id)
            return

        if not action_unlock.is_study_action(action_id):
            rsp.status = StatusCode.StatusCode_FAIL
            session.send(MsgId.ActionStudyRsp, rsp, packet_id)
            return

        # Must have a live learn offer from a nearby performer's SendAction.
        if not action_unlock.consume_study_offer(
            session.scene_id, session.channel_id, action_id
        ):
            rsp.status = StatusCode.StatusCode_FAIL
            session.send(MsgId.ActionStudyRsp, rsp, packet_id)
            return

        # Persist timed unlock first so a disconnect mid-notice still keeps it.
        expire_ms = action_unlock.unlock_study(session.player_id, action_id)

        rsp.status = StatusCode.StatusCode_OK
        session.send(MsgId.ActionStudyRsp, rsp, packet_id)  # 2209,2210

        # Scene broadcast: someone learned this action.
        notice = ActionStudyNotice()
        notice.status = StatusCode.StatusCode_OK
        notice.player_id = session.player_id
        notice.name = session.player_name
        notice.action_id = action_id
        for s in get_session():
            if s.scene_id == session.scene_id and s.channel_id == session.channel_id:
                s.send(MsgId.ActionStudyNotice, notice, 0)  # 2212

        # Update the learner's unlock UI (study timer + permanent snapshot delta).
        action_unlock.notify_study_unlock(session, action_id, expire_ms)

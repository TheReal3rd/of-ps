from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId

from proto.net_pb2 import GetLifeSkillReq, GetLifeSkillRsp, StatusCode

import utils.db as db


@packet_handler(MsgId.GetLifeSkillReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = GetLifeSkillReq()
        req.ParseFromString(data)

        rsp = GetLifeSkillRsp()
        rsp.status = StatusCode.StatusCode_OK
        rsp.life_type = req.life_type
        # Player-owned levels only (Sewing/Spin included — not static spell table).
        skills = db.get_life_skills(session.player_id, req.life_type)
        for skill_id, (lv, start_time) in skills.items():
            skill = rsp.skill_info.add()
            skill.skill_id = skill_id
            skill.lv = lv
            skill.start_study_time = start_time
        session.send(MsgId.GetLifeSkillRsp, rsp, packet_id)  # 1395,1396

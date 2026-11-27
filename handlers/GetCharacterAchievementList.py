from proto.net_pb2 import Character as PbChar

from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId

from proto.net_pb2 import (
    Achieve,
    GetCharacterAchievementListReq,
    GetCharacterAchievementListRsp,
    StatusCode,
)
import utils.db as db
from utils import shop_state


@packet_handler(MsgId.GetCharacterAchievementListReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = GetCharacterAchievementListReq()
        req.ParseFromString(data)
        chr_id = req.character_id

        rsp = GetCharacterAchievementListRsp()
        rsp.status = StatusCode.StatusCode_OK
        entries = db.get_character_achievement_lst(session.player_id, chr_id) or []
        achieve_ids = [
            entry.get("achieve_i_d")
            for entry in entries
            if isinstance(entry, dict) and entry.get("achieve_i_d")
        ]
        blobs = db.get_achieves(session.player_id, achieve_ids)
        for a_id in achieve_ids:
            achieve_b = blobs.get(int(a_id))
            if not achieve_b:
                continue
            tmp = Achieve()
            tmp.ParseFromString(achieve_b)
            if tmp.count <= 0:
                continue
            rsp.character_achievement_lst.add().CopyFrom(tmp)
        rsp.character_id = chr_id

        # Heal Master unlock from shop buy_times before reporting status —
        # ShopBuy can leave buy_times=1 with is_unlock_payment still false.
        c = shop_state.heal_character_payment(session.player_id, chr_id)
        if c is not None:
            rsp.rewarded_id_lst.extend(c.reward_index_lst)
            rsp.has_rewarded_ids.extend(c.reward_index_lst)
            rsp.is_unlocked_payment = bool(c.is_unlock_payment)
        else:
            chars = db.get_characters(session.player_id, chr_id)
            if chars:
                legacy = PbChar()
                legacy.ParseFromString(chars[0])
                rsp.rewarded_id_lst.extend(legacy.reward_index_lst)
                rsp.has_rewarded_ids.extend(legacy.reward_index_lst)
                rsp.is_unlocked_payment = bool(legacy.is_unlock_payment)

        session.send(MsgId.GetCharacterAchievementListRsp, rsp, packet_id)  # 1479,1480

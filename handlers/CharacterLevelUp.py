from config import Config
from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId

import logging

from proto.net_pb2 import (
    CharacterLevelUpReq,
    CharacterLevelUpRsp,
    StatusCode,
    PackNotice,
    Character,
)

import utils.db as db
from utils import item_mgr
from utils.res_loader import res
from utils import achieve_track
import utils.packet_trace as packet_trace

logger = logging.getLogger(__name__)

"""
# 角色升级 1039 1040
经验源 Item.json tag19 道具的 relate_i_d(190=1000/191=5000/192=20000)。
升级曲线 Character.level.datas[0].level_info: 字段 level / need_exp。
"""


def _exp_per_item(item_id):
    for e in res["Item"]["item"]["datas"]:
        if e.get("i_d") == item_id:
            return int(e.get("relate_i_d", 0) or 0)
    return 0


def _level_curve(growth_level_id=1):
    """Map current_level -> exp required to reach current_level+1."""
    datas = res["Character"]["level"]["datas"]
    if not datas:
        return {}
    row = None
    for d in datas:
        if isinstance(d, dict) and d.get("i_d") == growth_level_id:
            row = d
            break
    if row is None:
        row = datas[0]
    info = row.get("level_info") or ()
    curve = {}
    for e in info:
        if not isinstance(e, dict):
            continue
        # Current dump uses level/need_exp; older dumps used character_id/exp.
        lvl = e.get("level", e.get("character_id"))
        need = e.get("need_exp", e.get("exp"))
        if lvl is None or need is None:
            continue
        curve[int(lvl)] = int(need)
    return curve


def _growth_level_id(char_id: int) -> int:
    for e in res["Character"]["character"]["datas"]:
        if e.get("i_d") == char_id:
            return int(e.get("growth_level_i_d") or 1)
    return 1


@packet_handler(MsgId.CharacterLevelUpReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = CharacterLevelUpReq()
        req.ParseFromString(data)

        rsp = CharacterLevelUpRsp()
        rsp.status = StatusCode.StatusCode_OK

        character_data_list = db.get_characters(session.player_id, req.char_id)
        if not character_data_list:
            rsp.status = StatusCode.StatusCode_CharNotExist
            session.send(MsgId.CharacterLevelUpRsp, rsp, packet_id)
            return

        nums = list(req.nums) + [0] * (3 - len(req.nums))
        costs = []
        total_exp = 0
        for idx, item_id in enumerate(Config.CHARACTER_LEVEL_UP_ENERGY_ITEMS):
            want = int(nums[idx] or 0)
            if want <= 0:
                continue
            owned = item_mgr.get_num(session.player_id, item_id)
            use = min(want, owned)
            if use <= 0:
                continue
            costs.append((item_id, use))
            total_exp += use * _exp_per_item(item_id)
            if use < want:
                logger.info(
                    "CharacterLevelUp clamp item=%s want=%s owned=%s use=%s",
                    item_id,
                    want,
                    owned,
                    use,
                )

        if total_exp <= 0:
            rsp.status = StatusCode.StatusCode_ITEM_NOT_ENOUGH
            logger.warning(
                "CharacterLevelUp NOT_ENOUGH player=%s char=%s nums=%s "
                "owned=%s",
                session.player_id,
                req.char_id,
                nums,
                [
                    item_mgr.get_num(session.player_id, i)
                    for i in Config.CHARACTER_LEVEL_UP_ENERGY_ITEMS
                ],
            )
            packet_trace.trace(
                "level",
                MsgId.CharacterLevelUpReq,
                session,
                packet_id,
                data,
                note="no usable energy drinks",
                extra={"char_id": req.char_id, "nums": nums},
            )
            session.send(MsgId.CharacterLevelUpRsp, rsp, packet_id)
            return

        notice = PackNotice()
        notice.status = StatusCode.StatusCode_OK
        with achieve_track.batch(session):
            if costs and not item_mgr.consume_items(
                session.player_id,
                costs,
                pack_notice=notice,
                session=session,
            ):
                rsp.status = StatusCode.StatusCode_ITEM_NOT_ENOUGH
                session.send(MsgId.CharacterLevelUpRsp, rsp, packet_id)
                return
            achieve_track.report(
                session, "energy_drink", amount=sum(c[1] for c in costs)
            )

            character = Character()
            character.ParseFromString(character_data_list[0])
            curve = _level_curve(_growth_level_id(req.char_id))
            if not curve:
                logger.error("CharacterLevelUp empty level curve")
                rsp.status = StatusCode.StatusCode_CFG_NOT_FOUND
                session.send(MsgId.CharacterLevelUpRsp, rsp, packet_id)
                return

            new_level = int(character.level or 1)
            new_exp = int(character.exp or 0) + total_exp
            max_level = int(character.max_level or 0) or max(curve.keys(), default=1)
            while new_level < max_level:
                need = curve.get(new_level)
                if need is None or new_exp < need:
                    break
                new_exp -= need
                new_level += 1
            if new_level >= max_level:
                new_exp = 0

            character.level = new_level
            character.exp = new_exp
            db.set_character(
                session.player_id, req.char_id, character.SerializeToString()
            )
            achieve_track.report(
                session,
                "character_level",
                match=req.char_id,
                level=new_level,
            )
            achieve_track.character_level_count(session)
            if achieve_track.captain_id(session.player_id) == req.char_id:
                achieve_track.captain_level(session, new_level)

            rsp.char_id = req.char_id
            rsp.level = new_level
            rsp.exp = new_exp
            logger.info(
                "CharacterLevelUp OK player=%s char=%s level=%s exp=%s "
                "gained_exp=%s costs=%s",
                session.player_id,
                req.char_id,
                new_level,
                new_exp,
                total_exp,
                costs,
            )
            packet_trace.trace(
                "level",
                MsgId.CharacterLevelUpReq,
                session,
                packet_id,
                data,
                note="level up ok",
                extra={
                    "char_id": req.char_id,
                    "level": new_level,
                    "exp": new_exp,
                    "gained_exp": total_exp,
                    "costs": costs,
                },
            )
            session.send(MsgId.CharacterLevelUpRsp, rsp, packet_id)
            if len(notice.items):
                session.send(MsgId.PackNotice, notice, 0)

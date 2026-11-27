from config import Config
from proto.net_pb2 import LifeSkillLevelUpNotice

from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId

import math
import time

from proto.net_pb2 import (
    LifeSkillLevelUpReq,
    LifeSkillLevelUpRsp,
    StatusCode,
    LifeBaseInfo,
    PackNotice,
)

import utils.db as db
from utils.res_loader import res
from utils import item_mgr as items_util
from utils import achieve_track

# 成就: 学习生活技能类型映射已移入 achieve_track(事件 learn_life_skill)


def _skill_cfg(life_type, skill_id):
    """返回 (逐级条目 tuple, 生活等级需求键, 材料键); 表缺失返回 (None, ...)。
    技能 id 不在表中时返回空 tuple。"""
    m = Config.LIFE_SKILL_LEVEL_UP_SKILL_TABLES.get(life_type)
    if not m:
        return None, None, None
    fname, tname, items_key, lv_key, need_key = m
    for e in res.get(fname, {}).get(tname, {}).get("datas") or ():
        if e.get("i_d") == skill_id:
            return e.get(items_key, ()) or (), lv_key, need_key
    return (), lv_key, need_key


def _life_level(player_id, life_type):
    life_blob = db.get_life(player_id, life_type)
    if life_blob:
        info = LifeBaseInfo()
        info.ParseFromString(life_blob)
        return max(info.level, 1)
    return 1


def _level_row(levels, level):
    for e in levels:
        if e.get("level") == level:
            return e
    return None


def _force_cost(remaining_sec):
    """Starstone cost for clearing remaining study time (ClearCDByItemConfig)."""
    item_id = int(getattr(Config, "LIFE_SKILL_FORCE_STUDY_ITEM_ID", 102) or 102)
    per = int(
        getattr(Config, "LIFE_SKILL_FORCE_STUDY_SECONDS_PER_ITEM", 300) or 300
    )
    if not item_id or remaining_sec <= 0:
        return item_id, 0
    return item_id, max(1, int(math.ceil(remaining_sec / float(per))))


def _consume_force(session, rsp, remaining_sec):
    """Consume force-study items; attach deltas to rsp.items. False on fail."""
    item_id, cost = _force_cost(remaining_sec)
    if cost <= 0:
        return True
    pack = PackNotice()
    pack.status = StatusCode.StatusCode_OK
    if not items_util.consume_items(
        session.player_id,
        [(item_id, cost)],
        pack_notice=pack,
        session=session,
    ):
        return False
    for it in pack.items:
        rsp.items.add().CopyFrom(it)
    session.send(MsgId.PackNotice, pack, 0)
    return True


def _finished_start(now, need_time):
    """start_study_time that makes remaining study time <= 0 on the client.

    Must be non-zero so proto3 serializes the field (0 is omitted on the wire
    and a merging client would keep the old in-progress timestamp).
    """
    need_time = max(int(need_time or 0), 1)
    return max(1, int(now) - need_time)


def _fill_skills(msg_life_skill, life_type, skills):
    """Echo every owned skill so the client replaces local state fully."""
    msg_life_skill.Clear()
    msg_life_skill.life_type = life_type
    for skill_id, (lv, start_time) in sorted(skills.items()):
        sk = msg_life_skill.life_skill_info.add()
        sk.skill_id = skill_id
        sk.lv = lv
        sk.start_study_time = start_time


def _emit(session, rsp, packet_id, life_type, skills, send_notice=True):
    _fill_skills(rsp.life_skills, life_type, skills)
    session.send(MsgId.LifeSkillLevelUpRsp, rsp, packet_id)

    # Official traffic only shows LifeSkillLevelUpRsp. A follow-up Notice can
    # re-arm the study CD coroutine on the client after force-complete.
    if not send_notice:
        return

    _n = LifeSkillLevelUpNotice()
    _n.status = StatusCode.StatusCode_OK
    _ls = _n.life_skills.add()
    _fill_skills(_ls, life_type, skills)
    for it in rsp.items:
        _n.items.add().CopyFrom(it)
    session.send(MsgId.LifeSkillLevelUpNotice, _n, 0)


@packet_handler(MsgId.LifeSkillLevelUpReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = LifeSkillLevelUpReq()
        req.ParseFromString(data)

        rsp = LifeSkillLevelUpRsp()
        rsp.status = StatusCode.StatusCode_OK
        rsp.is_force_study = req.is_force_study

        now = int(time.time())

        def fail(code):
            rsp.status = code
            session.send(MsgId.LifeSkillLevelUpRsp, rsp, packet_id)  # 1393,1394
            return

        levels, lv_key, need_key = _skill_cfg(req.life_type, req.skill_id)
        if levels is None:
            fail(StatusCode.StatusCode_CFG_NOT_FOUND)
            return

        skills = db.get_life_skills(session.player_id, req.life_type)
        lv, start_time = skills.get(req.skill_id, (0, 0))

        if not levels:
            fail(StatusCode.StatusCode_PlayerLifeSkillNotExist)
            return

        # Force-study while a timer is running: finish current study only.
        if req.is_force_study and lv >= 1:
            cur_row = _level_row(levels, lv)
            need_time = int((cur_row or {}).get("need_time", 0) or 0)
            if start_time and need_time and now < start_time + need_time:
                remaining = start_time + need_time - now
                if not _consume_force(session, rsp, remaining):
                    fail(StatusCode.StatusCode_ITEM_NOT_ENOUGH)
                    return
                done_start = _finished_start(now, need_time)
                skills[req.skill_id] = (lv, done_start)
                db.set_life_skills(session.player_id, req.life_type, skills)
                # No Notice — client applies Rsp (is_force_study + finished time).
                _emit(
                    session,
                    rsp,
                    packet_id,
                    req.life_type,
                    skills,
                    send_notice=False,
                )
                return

        max_lv = max(e.get("level", 0) for e in levels)
        if lv >= max_lv:
            fail(StatusCode.StatusCode_LifeSkillMaxLv)
            return
        cfg = _level_row(levels, lv + 1)
        if cfg is None:
            fail(StatusCode.StatusCode_CFG_NOT_FOUND)
            return
        # 生活等级需求(need_cook_level / need_spin_level 等)
        if lv_key and cfg.get(lv_key, 0) > _life_level(session.player_id, req.life_type):
            fail(StatusCode.StatusCode_LifeLvNotEnough)
            return
        # 上一级仍在学习中时, 非强制学习不可继续升下一级
        if lv >= 1 and not req.is_force_study:
            prev_row = _level_row(levels, lv)
            prev_time = int((prev_row or {}).get("need_time", 0) or 0)
            if start_time and now < start_time + prev_time:
                fail(StatusCode.StatusCode_SkillAlreadyStudy)
                return
        # 汇总消耗: need_currency + *_need_item 材料(原子扣除)
        needs = {}
        if cfg.get("need_currency_i_d"):
            needs[cfg["need_currency_i_d"]] = cfg.get("need_currency_count", 0)
        if need_key:
            for m in cfg.get(need_key, ()) or ():
                if m.get("need_item_i_d"):
                    needs[m["need_item_i_d"]] = needs.get(
                        m["need_item_i_d"], 0
                    ) + m.get("need_item_count", 0)
        pack = PackNotice()
        pack.status = StatusCode.StatusCode_OK
        if needs:
            for iid, cnt in needs.items():
                if items_util.get_num(session.player_id, iid) < cnt:
                    fail(StatusCode.StatusCode_ITEM_NOT_ENOUGH)
                    return
            if not items_util.consume_items(
                session.player_id,
                list(needs.items()),
                pack_notice=pack,
                session=session,
            ):
                fail(StatusCode.StatusCode_ITEM_NOT_ENOUGH)
                return
            for it in pack.items:
                rsp.items.add().CopyFrom(it)
            session.send(MsgId.PackNotice, pack, 0)

        new_need = int(cfg.get("need_time", 0) or 0)
        # Force-study on level-up: also pay to skip the new level's wait.
        if req.is_force_study and new_need > 0:
            if not _consume_force(session, rsp, new_need):
                fail(StatusCode.StatusCode_ITEM_NOT_ENOUGH)
                return

        skills = db.get_life_skills(session.player_id, req.life_type)
        lv, _ = skills.get(req.skill_id, (0, 0))
        lv += 1
        if req.is_force_study:
            start = _finished_start(now, new_need)
        else:
            start = now
        skills[req.skill_id] = (lv, start)
        db.set_life_skills(session.player_id, req.life_type, skills)

        achieve_track.report(session, "learn_life_skill", life_type=req.life_type)
        _emit(
            session,
            rsp,
            packet_id,
            req.life_type,
            skills,
            send_notice=not req.is_force_study,
        )

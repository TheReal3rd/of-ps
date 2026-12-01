from config import Config
from proto.net_pb2 import LifeSkillLevelUpNotice

from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId

import math
import time

from proto.net_pb2 import (
    GetLifeSkillRsp,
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


def _need_time(levels, lv):
    row = _level_row(levels, lv)
    return int((row or {}).get("need_time", 0) or 0)


def study_remaining(levels, lv, start_time, now):
    """Seconds left on the level currently being studied. 0 means it is done."""
    need = _need_time(levels, lv)
    start_time = int(start_time or 0)
    if lv < 1 or start_time <= 0 or need <= 0:
        return 0
    return max(0, start_time + need - int(now))


def finished_start():
    """start_study_time that is already complete.

    Proto3 drops 0, and a client that merges fields would keep the old
    in-progress timestamp. 1 is on the wire and is decades before now, so
    remaining study time is zero.
    """
    return 1


def _fill_skills(msg_life_skill, life_type, skills):
    """Echo every owned skill so the client replaces local state fully."""
    msg_life_skill.Clear()
    msg_life_skill.life_type = life_type
    for skill_id, (lv, start_time) in sorted(skills.items()):
        sk = msg_life_skill.life_skill_info.add()
        sk.skill_id = skill_id
        sk.lv = lv
        sk.start_study_time = start_time


def _push_skills(session, life_type, skills):
    """Full skill snapshot. The level-up notice restarts the study timer, so a
    finished upgrade is published on GetLifeSkillRsp, which replaces skill state.
    """
    snap = GetLifeSkillRsp()
    snap.status = StatusCode.StatusCode_OK
    snap.life_type = life_type
    for skill_id, (lv, start_time) in sorted(skills.items()):
        skill = snap.skill_info.add()
        skill.skill_id = skill_id
        skill.lv = lv
        skill.start_study_time = int(start_time or 0)
    session.send(MsgId.GetLifeSkillRsp, snap, 0)


def _emit(session, rsp, packet_id, life_type, skills, send_notice=True):
    _fill_skills(rsp.life_skills, life_type, skills)
    session.send(MsgId.LifeSkillLevelUpRsp, rsp, packet_id)
    # A LifeSkillLevelUpNotice is how a newly started study arms its timer.
    # Force-complete must not send one: the client treats that notice as a new
    # study and the countdown starts over. Push GetLifeSkillRsp instead so the
    # panel replaces the in-progress row with the finished one.
    if not send_notice:
        _push_skills(session, life_type, skills)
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

        def fail(code, skills=None):
            rsp.status = code
            if skills is not None:
                _fill_skills(rsp.life_skills, req.life_type, skills)
            session.send(MsgId.LifeSkillLevelUpRsp, rsp, packet_id)  # 1393,1394
            # A speed-up that cannot start the next level still has to correct
            # the panel, or the client keeps the old countdown.
            if skills is not None and req.is_force_study:
                _push_skills(session, req.life_type, skills)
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

        # Force-study while a timer is running: finish this level only.
        # Do not raise the stored level again; it was raised when study began.
        if req.is_force_study and study_remaining(levels, lv, start_time, now) > 0:
            remaining = study_remaining(levels, lv, start_time, now)
            if not _consume_force(session, rsp, remaining):
                fail(StatusCode.StatusCode_ITEM_NOT_ENOUGH, skills)
                return
            skills[req.skill_id] = (lv, finished_start())
            db.set_life_skills(session.player_id, req.life_type, skills)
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
            fail(StatusCode.StatusCode_LifeSkillMaxLv, skills)
            return
        cfg = _level_row(levels, lv + 1)
        if cfg is None:
            fail(StatusCode.StatusCode_CFG_NOT_FOUND, skills)
            return
        # 生活等级需求(need_cook_level / need_spin_level 等)
        if lv_key and cfg.get(lv_key, 0) > _life_level(session.player_id, req.life_type):
            fail(StatusCode.StatusCode_LifeLvNotEnough, skills)
            return
        # 上一级仍在学习中时, 非强制学习不可继续升下一级
        if lv >= 1 and not req.is_force_study:
            if study_remaining(levels, lv, start_time, now) > 0:
                fail(StatusCode.StatusCode_SkillAlreadyStudy, skills)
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
                    fail(StatusCode.StatusCode_ITEM_NOT_ENOUGH, skills)
                    return
            if not items_util.consume_items(
                session.player_id,
                list(needs.items()),
                pack_notice=pack,
                session=session,
            ):
                fail(StatusCode.StatusCode_ITEM_NOT_ENOUGH, skills)
                return
            for it in pack.items:
                rsp.items.add().CopyFrom(it)
            session.send(MsgId.PackNotice, pack, 0)

        new_need = int(cfg.get("need_time", 0) or 0)
        # Force-study on level-up: also pay to skip the new level's wait.
        if req.is_force_study and new_need > 0:
            if not _consume_force(session, rsp, new_need):
                fail(StatusCode.StatusCode_ITEM_NOT_ENOUGH, skills)
                return

        skills = db.get_life_skills(session.player_id, req.life_type)
        lv, _ = skills.get(req.skill_id, (0, 0))
        lv += 1
        # A forced upgrade is stored already finished. A normal upgrade stores
        # the real start so the countdown matches the level's need_time.
        start = finished_start() if req.is_force_study else now
        skills[req.skill_id] = (lv, start)
        db.set_life_skills(session.player_id, req.life_type, skills)

        # Count the level when it is granted. Speed-up of a study that already
        # counted this level must not count it again (that path returns above).
        achieve_track.report(session, "learn_life_skill", life_type=req.life_type)
        _emit(
            session,
            rsp,
            packet_id,
            req.life_type,
            skills,
            send_notice=not req.is_force_study,
        )

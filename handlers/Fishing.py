from config import Config
from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId

import random
import threading

from proto.net_pb2 import (
    FishingReq,
    FishingRsp,
    StatusCode,
    FishingResultNotice,
    LifeBaseInfo,
    LifeProficiencyNotice,
    LifeType,
)

import utils.db as db
import utils.life_achieve as life_achieve
from utils import item_mgr
from utils.res_loader import res
from utils import achieve_track
from utils.pb_create import make_Achieve


def _fishing_level(player_id):
    life_blob = db.get_life(player_id, LifeType.LIFE_TYPE_Fishing)
    if life_blob:
        info = LifeBaseInfo()
        info.ParseFromString(life_blob)
        return max(info.level, 1)
    return 1


def _cast_cost(level):
    """每次垂钓消耗查 Fishing.fishing_level(i_d=垂钓等级) 的
    need_item_i_d/need_item_count(全表 1~10 级均为精力11 x1)"""
    for e in res["Fishing"]["fishing_level"]["datas"]:
        if e.get("i_d") == level:
            return (
                e.get("need_item_i_d", Config.FISHING_COST_ITEM_FALLBACK),
                e.get("need_item_count", Config.FISHING_COST_COUNT_FALLBACK),
            )
    return Config.FISHING_COST_ITEM_FALLBACK, Config.FISHING_COST_COUNT_FALLBACK


@packet_handler(MsgId.FishingReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = FishingReq()
        req.ParseFromString(data)

        rsp = FishingRsp()
        rsp.is_cancel = req.is_cancel

        # Cancel in-progress cast: stop pending result grant.
        if req.is_cancel:
            session.fishing = False
            rsp.status = StatusCode.StatusCode_OK
            session.send(MsgId.FishingRsp, rsp, packet_id)
            return

        fishing_level = _fishing_level(session.player_id)
        cost_item_id, cost_count = _cast_cost(fishing_level)
        bait_id = int(req.fishing_box_id or 0)

        # Require bait/endurance up front; bait is only deducted on a successful catch.
        if bait_id and item_mgr.get_num(session.player_id, bait_id) < 1:
            rsp.status = StatusCode.StatusCode_ITEM_NOT_ENOUGH
            session.send(MsgId.FishingRsp, rsp, packet_id)
            return
        if cost_item_id and cost_count > 0:
            if item_mgr.get_num(session.player_id, cost_item_id) < cost_count:
                rsp.status = StatusCode.StatusCode_ITEM_NOT_ENOUGH
                session.send(MsgId.FishingRsp, rsp, packet_id)
                return

        session.fishing = True
        # Token so a newer cast / cancel does not deliver this cast's loot.
        cast_token = int(session.fishing_cast_token) + 1
        session.fishing_cast_token = cast_token

        rsp.status = StatusCode.StatusCode_OK
        rsp.fishing_event_result.cost_endurance = cost_count
        total_time = random.randint(3, 20)
        rsp.fishing_event_result.cost_time = total_time
        remaining = total_time
        while remaining > 1:
            event = rsp.fishing_event_result.fishing_event_list.add()
            event_s = random.sample(res["Fishing"]["fishing_event"]["datas"], 1)[0]
            event.i_d = event_s["i_d"]
            event.index = random.sample(event_s["fishing_event_items"], 1)[0]["index"]
            remaining -= 5

        has_fish = random.randint(0, 1)
        fish_id = 0
        fish_item_id = 0
        if has_fish:
            # 鱼按 Fishing.fishing_info 的 need_level<=垂钓等级 且 is_show 过滤,
            # 长度取该鱼 min_size~max_size
            candidates = [
                f
                for f in res["Fishing"]["fishing_info"]["datas"]
                if f.get("is_show") and f.get("need_level", 1) <= fishing_level
            ]
            if not candidates:
                candidates = list(res["Fishing"]["fishing_info"]["datas"])
            fish_s = random.sample(candidates, 1)[0]
            fish_id = fish_s["i_d"]
            fish_item_id = int(fish_s.get("item_i_d") or fish_id)
            fish = rsp.fishing_event_result.fish_infos.add()
            fish.i_d = fish_id
            fish.length = random.uniform(
                fish_s.get("min_size", 1), fish_s.get("max_size", 200)
            )
        session.send(MsgId.FishingRsp, rsp, packet_id)  # 1397,1398

        # 鱼获计入任务/成就进度(条件 param=鱼 id)
        if has_fish:
            make_Achieve(session, fish_id)
            info_s = next(
                f
                for f in res["Fishing"]["fishing_info"]["datas"]
                if f["i_d"] == fish_id
            )
            life_blob = db.get_life(session.player_id, LifeType.LIFE_TYPE_Fishing)
            if life_blob:
                life_info = LifeBaseInfo()
                life_info.ParseFromString(life_blob)
                life_info.proficiency_value += 10
                db.set_life(
                    session.player_id,
                    LifeType.LIFE_TYPE_Fishing,
                    life_info.SerializeToString(),
                )
                prof_notice = LifeProficiencyNotice()
                prof_notice.status = StatusCode.StatusCode_OK
                prof_notice.life_proficiency.life_type = LifeType.LIFE_TYPE_Fishing
                prof_notice.life_proficiency.proficiency_value = (
                    life_info.proficiency_value
                )
                session.send(MsgId.LifeProficiencyNotice, prof_notice, 0)
                life_achieve.notify(session, LifeType.LIFE_TYPE_Fishing)
            achieve_track.report(
                session,
                "fish",
                fish=fish_id,
                day=info_s.get("new_day_type"),
                classify=info_s.get("new_fish_classify_type"),
            )
        else:
            achieve_track.report(session, "fish_fail")

        # FishingRsp returns immediately; deliver costs/loot after cost_time.
        # Do not sleep again inside the callback (Timer already waits).
        cost_time = rsp.fishing_event_result.cost_time

        def _finish():
            if (
                not session.fishing
                or session.running is False
                or session.fishing_cast_token != cast_token
            ):
                return
            result = FishingResultNotice()
            result.status = StatusCode.StatusCode_OK

            cost_list = []
            if cost_item_id and cost_count > 0:
                cost_list.append((cost_item_id, cost_count))
            # Bait is consumed only when something is successfully caught.
            if has_fish and bait_id:
                cost_list.append((bait_id, 1))
            if cost_list:
                item_mgr.consume_items(
                    session.player_id,
                    cost_list,
                    pack_notice=result,
                    session=session,
                )

            if has_fish and fish_item_id:
                item_mgr.grant_items(
                    session.player_id,
                    [(fish_item_id, 1)],
                    pack_notice=result,
                    session=session,
                )

            session.send(MsgId.FishingResultNotice, result, 0)

        _timer = threading.Timer(cost_time, _finish)
        _timer.daemon = True
        _timer.start()

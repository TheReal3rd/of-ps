from config import Config
import random
import time

from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId

from proto.net_pb2 import (
    ActivityTurntableDrawReq,
    ActivityTurntableDrawRsp,
    StatusCode,
    PackNotice,
)
import utils.db as db
from utils.res_loader import res
from utils import activity_state
from utils.activity_state import template_id

"""
# 活动转盘/扭蛋机抽奖 2635 2636 (Gashapon / gacha ball)
配置来源 ActivityTurntable.json:
- activity_turntable: turntable_pool_i_d, cost_item_i_d(扭蛋币126),
  first_one_need_item_num=展示原价, one_need_item_num=实扣数量;
  首抽折扣由 single_discount 告知客户端, 服务端按 one_need 计费
- turntable_pool_item: index/item/limit_num/weight/is_special
规则: 主题款抽完后剩余全部赠送; 10连提前抽尽只扣实抽次数(未用币不扣即退还)
"""


def _turntable_cfg(activity_id):
    for row in res["ActivityTurntable"]["activity_turntable"]["datas"]:
        if row.get("i_d") == template_id(activity_id):
            return row
    return None


def _pool_items(pool_id):
    for row in res["ActivityTurntable"]["turntable_pool"]["datas"]:
        if row.get("i_d") == pool_id:
            return row.get("turntable_pool_item", ())
    return ()


def _remaining(items, used):
    out = []
    for it in items:
        limit = it.get("limit_num", 0)
        have = used.get(it.get("index", 0), 0)
        if not limit:
            continue
        left = limit - have
        if left > 0:
            out.append((it, left))
    return out


def _specials_cleared(items, used):
    specials = [it for it in items if it.get("is_special")]
    if not specials:
        return False
    for it in specials:
        limit = it.get("limit_num", 0) or 1
        if used.get(it.get("index", 0), 0) < limit:
            return False
    return True


@packet_handler(MsgId.ActivityTurntableDrawReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = ActivityTurntableDrawReq()
        req.ParseFromString(data)

        rsp = ActivityTurntableDrawRsp()
        rsp.activity_id = req.activity_id

        from utils import gacha_ball

        if (
            gacha_ball.ball_rotation_enabled()
            and req.activity_id not in gacha_ball.evergreen_offers()
        ):
            rsp.status = StatusCode.StatusCode_FAIL
            session.send(MsgId.ActivityTurntableDrawRsp, rsp, packet_id)
            return

        cfg = _turntable_cfg(req.activity_id)
        items = _pool_items(cfg.get("turntable_pool_i_d")) if cfg else ()
        if not items:
            rsp.status = StatusCode.StatusCode_CFG_NOT_FOUND
            session.send(MsgId.ActivityTurntableDrawRsp, rsp, packet_id)  # 2635,2636
            return

        draw_times = min(max(req.draw_times, 1), Config.TURNTABLE_MAX_DRAW_TIMES)
        cost_item = cfg.get("cost_item_i_d", 0)
        # first_one_need_item_num is the pre-discount list price for client UI;
        # actual debit is one_need_item_num per successful pull.
        one_num = cfg.get("one_need_item_num", 1) or 1

        pack = PackNotice()
        pack.status = StatusCode.StatusCode_OK

        used = db.get_turntable_used_counts(session.player_id, req.activity_id)

        plan = []
        for _ in range(draw_times):
            avail = [
                it
                for it in items
                if used.get(it.get("index", 0), 0) < it.get("limit_num", 0)
                or not it.get("limit_num", 0)
            ]
            if not avail:
                break
            weights = [it.get("weight", 0) for it in avail]
            if sum(weights) > 0:
                hit = random.choices(avail, weights=weights)[0]
            else:
                hit = random.choice(avail)
            used[hit.get("index", 0)] = used.get(hit.get("index", 0), 0) + 1
            plan.append(hit)

        if not plan:
            rsp.status = StatusCode.StatusCode_TURNTABLE_NO_REWARD_REMAIN
            session.send(MsgId.ActivityTurntableDrawRsp, rsp, packet_id)  # 2635,2636
            return

        # Charge only successful pulls so early 10-draw exhaust refunds unused coins.
        cost = one_num * len(plan)
        if cost_item and not db.consume_item(session.player_id, cost_item, cost, pack):
            rsp.status = StatusCode.StatusCode_ITEM_NOT_ENOUGH
            session.send(MsgId.ActivityTurntableDrawRsp, rsp, packet_id)  # 2635,2636
            return

        # Theme items cleared → grant every remaining slot as a bonus (rules text).
        bonus = []
        if _specials_cleared(items, used):
            for it, left in _remaining(items, used):
                for _ in range(left):
                    used[it.get("index", 0)] = used.get(it.get("index", 0), 0) + 1
                    bonus.append(it)

        now = int(time.time())
        for it in plan + bonus:
            db.add_turntable_record(
                session.player_id,
                req.activity_id,
                it.get("index", 0),
                it.get("item_i_d", 0),
                it.get("item_num", 0),
                now,
            )

        rsp.status = StatusCode.StatusCode_OK
        rewards = []
        for it in plan + bonus:
            rsp.reward_indexes.append(it.get("index", 0))
            if it.get("item_i_d") and it.get("item_num", 0) > 0:
                rewards.append((it["item_i_d"], it["item_num"]))
        db.grant_rewards(session.player_id, rewards, rsp.rewards, pack)

        session.send(MsgId.ActivityTurntableDrawRsp, rsp, packet_id)  # 2635,2636
        session.send(MsgId.PackNotice, pack, 0)
        activity_state.sync_activity_notices(session, (6,))

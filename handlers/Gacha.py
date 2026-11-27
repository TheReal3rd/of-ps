from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId

from proto.net_pb2 import (
    GachaReq,
    GachaRsp,
    StatusCode,
    PackNotice,
    ItemDetail,
)
from config import Config
from utils.res_loader import res
import utils.db as db
from utils import item_mgr
from utils.pb_create import make_item
from utils import achieve_track
from utils import gacha_pool
import utils.packet_trace as packet_trace

import logging

logger = logging.getLogger(__name__)


@packet_handler(MsgId.GachaReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = GachaReq()
        req.ParseFromString(data)

        with achieve_track.batch(session):
            self._draw(session, req, packet_id)

    def _draw(self, session, req, packet_id):
        rsp = GachaRsp()
        rsp.status = StatusCode.StatusCode_OK
        rsp.info.gacha_id = req.gacha_id
        rsp.info.gacha_times = 1 if req.is_single else 10
        rsp1 = PackNotice()
        rsp1.status = StatusCode.StatusCode_OK

        info = gacha_pool.resolve_info(req.gacha_id)
        pity_cap = int(info.get("max_times") or 90)

        # Single → consume_item1; multi → consume_item2 (ticket / starstone).
        if req.is_single:
            cost_id = int(
                info.get("consume_item1_i_d")
                or info.get("consume_item2_i_d")
                or 0
            )
            cost_num = int(info.get("method1_count") or 1) * int(
                info.get("consume_item1_num") or info.get("consume_item2_num") or 1
            )
        else:
            cost_id = int(info.get("consume_item2_i_d") or 0)
            cost_num = int(info.get("consume_item2_num") or 0)

        if not cost_id or cost_num <= 0:
            rsp.status = StatusCode.StatusCode_CFG_NOT_FOUND
            logger.warning(
                "Gacha CFG cost missing gacha_id=%s info=%s", req.gacha_id, info
            )
            packet_trace.trace(
                "gacha",
                MsgId.GachaReq,
                session,
                packet_id,
                None,
                note="missing consume config",
                extra={"gacha_id": req.gacha_id},
            )
            session.send(MsgId.GachaRsp, rsp, packet_id)
            return

        if not item_mgr.consume_items(
            session.player_id,
            [(cost_id, cost_num)],
            pack_notice=rsp1,
            session=session,
        ):
            rsp.status = StatusCode.StatusCode_ITEM_NOT_ENOUGH
            session.send(MsgId.GachaRsp, rsp, packet_id)
            return

        gt = db.get_gacha_guarantee(session.player_id, req.gacha_id)
        pulls = 1 if req.is_single else 10
        for pull_i in range(pulls):
            force = None
            if (
                not Config.SKIP_QUESTS
                and req.gacha_id == 2000
                and req.is_single
                and db.get_total_gacha_num(session.player_id, 2000) == 0
                and pull_i == 0
            ):
                force = 102001

            r, gt, remain = gacha_pool.draw_one(
                req.gacha_id,
                guarantee_count=gt,
                is_single=bool(req.is_single),
                force_item=force,
            )

            c = False
            for i in res["Character"]["character"]["datas"]:
                if i["i_d"] == r:
                    item = rsp.items.add()
                    dup = item_mgr.grant_character(
                        session.player_id, r, item, pack_notice=rsp1
                    )
                    if not dup:
                        extra = ItemDetail()
                        make_item(107, 500, session.player_id, extra)
                        item.extras.add().CopyFrom(extra.main_item)
                        item_mgr.grant_items(
                            session.player_id,
                            [(107, 500)],
                            pack_notice=rsp1,
                            session=session,
                        )
                        for i2 in res["Item"]["item"]["datas"]:
                            if i2["i_d"] == item.main_item.item_id:
                                item.extra_quality = i2.get("quality", 0)
                                break
                    c = True
                    break
            if not c:
                item_mgr.grant_single_item(
                    session.player_id,
                    r,
                    num=1,
                    rsp_items=rsp.items,
                    pack_notice=rsp1,
                )
            else:
                rsp1.items.add().CopyFrom(item)
            db.add_gacha_record(session.player_id, req.gacha_id, r)

        db.set_gacha_guarantee(session.player_id, req.gacha_id, gt)
        # Always surface pity remaining for special / guarantee banners.
        if info.get("big_guarantee_pool_i_d") or gacha_pool.is_special_banner(
            req.gacha_id
        ):
            rsp.info.guarantee = max(0, pity_cap - gt)

        logger.info(
            "Gacha OK player=%s gacha_id=%s pulls=%s guarantee=%s",
            session.player_id,
            req.gacha_id,
            pulls,
            rsp.info.guarantee,
        )
        session.send(MsgId.GachaRsp, rsp, packet_id)
        session.send(MsgId.PackNotice, rsp1, 0)
        achieve_track.report(session, "gacha", amount=pulls)

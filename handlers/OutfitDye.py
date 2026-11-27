"""Apply a dye roll to an outfit slot (consumes selected colorant).

Random dyes (new_dye_type unset/0, e.g. item 401) sample the swirl palette.
Fixed dyes (new_dye_type == 1) always return DyeStuff color_r/g/b.
"""
from __future__ import annotations

import logging
from functools import lru_cache

from handlers.OutfitColorantSelect import ensure_swirl
from network.msg_id import MsgId
from network.packet_handler import PacketHandler, packet_handler
from proto.net_pb2 import OutfitDyeReq, OutfitDyeRsp, PackNotice, StatusCode
from utils.res_loader import res
from utils import achieve_track
from utils import item_mgr
import utils.db as db
import utils.packet_trace as packet_trace

logger = logging.getLogger(__name__)

# eBagItemDyeType: Random=0, Fixed=1
_DYE_TYPE_FIXED = 1


def _dye_stuff_cost() -> int:
    """Items consumed per dye roll.

    Prefer Config.OUTFIT_DYE_STUFF_COST (private-server default 1). Official
    GlobalConfig Fashion_DyeStuff_Num is 5 and was wiping stacks too fast.
    """
    from config import Config

    override = getattr(Config, "OUTFIT_DYE_STUFF_COST", None)
    if override is not None:
        return max(1, int(override))
    for e in res["GlobalConfig"]["config"]["datas"]:
        if e.get("key") == "Fashion_DyeStuff_Num":
            raw = e.get("values")
            if raw is None:
                break
            return max(1, int(raw[0] if isinstance(raw, (list, tuple)) else raw))
    return 1


@lru_cache(maxsize=1)
def _dye_cfg_by_id() -> dict:
    return {
        int(row["i_d"]): row
        for row in res.get("DyeStuff", {}).get("dye_data", {}).get("datas", ())
        if isinstance(row, dict) and row.get("i_d")
    }


def _fixed_rgb(colorant_id: int):
    """Return (r,g,b) for fixed dyes, else None (use probability swirl)."""
    cfg = _dye_cfg_by_id().get(int(colorant_id or 0))
    if not cfg:
        return None
    if int(cfg.get("new_dye_type") or 0) != _DYE_TYPE_FIXED:
        return None
    # Missing channels are 0 (e.g. Black Dye 403 → 0,0,0).
    return (
        int(cfg.get("color_r") or 0),
        int(cfg.get("color_g") or 0),
        int(cfg.get("color_b") or 0),
    )


@packet_handler(MsgId.OutfitDyeReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = OutfitDyeReq()
        req.ParseFromString(data)

        rsp = OutfitDyeRsp()
        rsp.status = StatusCode.StatusCode_OK
        rsp.outfit_id = req.outfit_id
        rsp.pos_color.pos = req.pos

        colorant = int(
            db.get_kv(session.player_id, "outfit_dye", "selected_colorant", 0) or 0
        )
        fixed = _fixed_rgb(colorant) if colorant else None

        if fixed is not None:
            # Fixed dye: always the configured colour (100%).
            rsp.pos_color.red, rsp.pos_color.green, rsp.pos_color.blue = fixed
            dye_mode = "fixed"
        else:
            # Random / probability dye: swirl palette (+ optional client specify).
            ensure_swirl(session)
            color_array = session.color_data[0].get_color_array(req.uvy, 5)
            if 0 < req.add_rate_color_index <= len(color_array):
                color = color_array[req.add_rate_color_index - 1]
                rsp.pos_color.red = int(color[0])
                rsp.pos_color.green = int(color[1])
                rsp.pos_color.blue = int(color[2])
            else:
                rsp.pos_color.CopyFrom(req.specify_color)
            dye_mode = "random"

        # Persist pending color for OutFitDyeSave.
        session.color_data[2].CopyFrom(rsp.pos_color)

        # Guarantee counter only meaningful for random dyes.
        if dye_mode == "random":
            cnt = int(db.get_kv(session.player_id, "outfit_dye", "guarantee", 0) or 0)
            cnt = 0 if cnt >= 10 else cnt + 1
            db.set_kv(session.player_id, "outfit_dye", "guarantee", cnt)
            rsp.total_guarantee_dye_num = cnt
        else:
            rsp.total_guarantee_dye_num = int(
                db.get_kv(session.player_id, "outfit_dye", "guarantee", 0) or 0
            )

        cost = _dye_stuff_cost()
        pack = None
        if colorant:
            owned = item_mgr.get_num(session.player_id, colorant)
            if owned < cost:
                rsp.status = StatusCode.StatusCode_ITEM_NOT_ENOUGH
                logger.warning(
                    "OutfitDye NOT_ENOUGH player=%s colorant=%s owned=%s need=%s "
                    "outfit=%s pos=%s",
                    session.player_id,
                    colorant,
                    owned,
                    cost,
                    req.outfit_id,
                    req.pos,
                )
                packet_trace.trace(
                    "dye",
                    MsgId.OutfitDyeReq,
                    session,
                    packet_id,
                    data,
                    note="no dye stuff in inventory",
                    extra={"colorant": colorant, "need": cost, "owned": owned},
                )
                session.send(MsgId.OutfitDyeRsp, rsp, packet_id)
                return
            pack = PackNotice()
            pack.status = StatusCode.StatusCode_OK
            if not item_mgr.consume_items(
                session.player_id,
                [(colorant, cost)],
                pack_notice=pack,
                session=session,
            ):
                rsp.status = StatusCode.StatusCode_ITEM_NOT_ENOUGH
                session.send(MsgId.OutfitDyeRsp, rsp, packet_id)
                return
            logger.info(
                "OutfitDye consume player=%s colorant=%s cost=%s owned_before=%s",
                session.player_id,
                colorant,
                cost,
                owned,
            )
            achieve_track.report(session, "outfit_dye")
        else:
            logger.warning(
                "OutfitDye with no selected colorant player=%s outfit=%s",
                session.player_id,
                req.outfit_id,
            )

        logger.info(
            "OutfitDye OK mode=%s player=%s outfit=%s pos=%s colorant=%s "
            "rgb=(%s,%s,%s)",
            dye_mode,
            session.player_id,
            req.outfit_id,
            req.pos,
            colorant,
            rsp.pos_color.red,
            rsp.pos_color.green,
            rsp.pos_color.blue,
        )
        packet_trace.trace(
            "dye",
            MsgId.OutfitDyeReq,
            session,
            packet_id,
            data,
            note=f"dye ok ({dye_mode})",
            extra={
                "mode": dye_mode,
                "outfit_id": req.outfit_id,
                "pos": req.pos,
                "scheme_index": req.scheme_index,
                "colorant": colorant,
                "rgb": [rsp.pos_color.red, rsp.pos_color.green, rsp.pos_color.blue],
            },
        )
        session.send(MsgId.OutfitDyeRsp, rsp, packet_id)
        if pack is not None and pack.items:
            session.send(MsgId.PackNotice, pack, 0)

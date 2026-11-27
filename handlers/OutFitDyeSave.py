"""Persist a pending dye color onto an outfit scheme slot."""
from __future__ import annotations

import logging

from network.msg_id import MsgId
from network.packet_handler import PacketHandler, packet_handler
from proto.net_pb2 import (
    OutFitDyeSaveReq,
    OutFitDyeSaveRsp,
    ItemDetail,
    PackNotice,
    StatusCode,
    Character,
    ServerSceneSyncDataNotice,
    SceneActionType,
)
from config import Config
import utils.db as db
from utils.res_loader import res
from utils import item_mgr
import utils.pb_create as pb_create
from utils.pb_create import _effective_outfit_preset
from server.scene_data import up_scene_action
import utils.packet_trace as packet_trace

logger = logging.getLogger(__name__)


def _parse_price(key: str, default: str = "102:100"):
    raw = next(
        (
            e.get("values")
            for e in res["GlobalConfig"]["config"]["datas"]
            if e.get("key") == key
        ),
        default,
    )
    if isinstance(raw, (list, tuple)):
        raw = raw[0] if raw else default
    pid_s, _, pnum_s = str(raw or default).partition(":")
    try:
        return int(pid_s), int(pnum_s or 100)
    except ValueError:
        return 102, 100


def _ensure_scheme(outfit_msg, scheme_index: int):
    """Grow dye_schemes to include scheme_index; unlock the target slot."""
    schemes = outfit_msg.dye_schemes
    while len(schemes) <= scheme_index:
        scheme = schemes.add()
        scheme.scheme_index = len(schemes) - 1
        scheme.is_un_lock = len(schemes) == 1 or scheme.scheme_index == scheme_index
    schemes[scheme_index].is_un_lock = True
    schemes[scheme_index].scheme_index = scheme_index
    return schemes[scheme_index]


def _broadcast_fashion(session, outfit_id: int) -> None:
    """Refresh scene fashion if the dyed piece is currently worn."""
    try:
        team = db.get_players_info(session.player_id, "team")[0]
        worn = False
        for char_id in team or ():
            if not char_id:
                continue
            blobs = db.get_characters(session.player_id, char_id)
            if not blobs:
                continue
            chr_msg = Character()
            chr_msg.ParseFromString(blobs[0])
            preset = _effective_outfit_preset(chr_msg)
            if preset is None:
                continue
            slots = (
                preset.hat,
                preset.hair,
                preset.clothes,
                preset.ornament,
                preset.pend_top,
                preset.pend_chest,
                preset.pend_pelvis,
                preset.pend_up_face,
                preset.pend_down_face,
                preset.pend_left_hand,
                preset.pend_right_hand,
                preset.pend_left_foot,
                preset.pend_right_foot,
            )
            if outfit_id in slots:
                worn = True
                break
        if not worn:
            return
        pb_create.make_ScenePlayer(session)
        sy = ServerSceneSyncDataNotice()
        sy.status = StatusCode.StatusCode_OK
        data = sy.data.add()
        data.player_id = session.player_id
        tmp = data.server_data.add()
        tmp.action_type = SceneActionType.SceneActionType_UPDATE_FASHION
        tmp.player.CopyFrom(session.scene_player)
        up_scene_action(session.scene_id, session.channel_id, sy)
    except Exception as exc:
        logger.warning("outfit dye scene sync failed: %s", exc)


@packet_handler(MsgId.OutFitDyeSaveReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = OutFitDyeSaveReq()
        req.ParseFromString(data)

        rsp = OutFitDyeSaveRsp()
        pack = None

        if not req.outfit_id:
            rsp.status = StatusCode.StatusCode_BAD_REQ
            session.send(MsgId.OutFitDyeSaveRsp, rsp, packet_id)
            return

        if req.scheme_index >= getattr(Config, "MAX_DYE_SCHEME_NUM", 16):
            rsp.status = StatusCode.StatusCode_BAD_REQ
            session.send(MsgId.OutFitDyeSaveRsp, rsp, packet_id)
            return

        item_b = db.get_item_detail(session.player_id, req.outfit_id)
        if not item_b:
            rsp.status = StatusCode.StatusCode_BAD_REQ
            logger.warning(
                "OutFitDyeSave missing outfit player=%s outfit=%s",
                session.player_id,
                req.outfit_id,
            )
            session.send(MsgId.OutFitDyeSaveRsp, rsp, packet_id)
            return

        if req.is_save_dye_result:
            pack = PackNotice()
            pack.status = StatusCode.StatusCode_OK
            price_id, price_num = _parse_price("Fashion_Customize_Color_Price")
            owned = item_mgr.get_num(session.player_id, price_id)
            if owned < price_num:
                if owned <= 0 and price_num > 0:
                    rsp.status = StatusCode.StatusCode_ITEM_NOT_ENOUGH
                    logger.warning(
                        "OutFitDyeSave NOT_ENOUGH player=%s price=%s:%s owned=0",
                        session.player_id,
                        price_id,
                        price_num,
                    )
                    packet_trace.trace(
                        "dye",
                        MsgId.OutFitDyeSaveReq,
                        session,
                        packet_id,
                        data,
                        note="save currency missing",
                        extra={"price_id": price_id, "price_num": price_num},
                    )
                    session.send(MsgId.OutFitDyeSaveRsp, rsp, packet_id)
                    return
                charge = min(price_num, owned)
            else:
                charge = price_num
            if charge > 0 and not item_mgr.consume_items(
                session.player_id,
                [(price_id, charge)],
                pack_notice=pack,
                session=session,
            ):
                rsp.status = StatusCode.StatusCode_ITEM_NOT_ENOUGH
                session.send(MsgId.OutFitDyeSaveRsp, rsp, packet_id)
                return

        rsp.status = StatusCode.StatusCode_OK

        if req.is_save_dye_result:
            pending = session.color_data[2]
            rsp.scheme_index = req.scheme_index
            rsp.pos_color.CopyFrom(pending)
            rsp.pos_color.pos = req.pos
            rsp.is_save_dye_result = True

            outfit = ItemDetail()
            outfit.ParseFromString(item_b)
            scheme = _ensure_scheme(outfit.main_item.outfit, req.scheme_index)

            find = False
            for color in scheme.colors:
                if color.pos == req.pos:
                    color.red = pending.red
                    color.green = pending.green
                    color.blue = pending.blue
                    find = True
                    break
            if not find:
                color = scheme.colors.add()
                color.CopyFrom(pending)
                color.pos = req.pos

            db.set_item_detail(
                session.player_id, outfit.SerializeToString(), req.outfit_id
            )
            rsp.items.add().CopyFrom(outfit)
            if pack is not None:
                pack.items.add().CopyFrom(outfit)

            logger.info(
                "OutFitDyeSave OK player=%s outfit=%s scheme=%s pos=%s "
                "rgb=(%s,%s,%s)",
                session.player_id,
                req.outfit_id,
                req.scheme_index,
                req.pos,
                pending.red,
                pending.green,
                pending.blue,
            )
            packet_trace.trace(
                "dye",
                MsgId.OutFitDyeSaveReq,
                session,
                packet_id,
                data,
                note="save ok",
                extra={
                    "outfit_id": req.outfit_id,
                    "scheme_index": req.scheme_index,
                    "pos": req.pos,
                    "rgb": [pending.red, pending.green, pending.blue],
                },
            )
            _broadcast_fashion(session, req.outfit_id)

        session.send(MsgId.OutFitDyeSaveRsp, rsp, packet_id)
        if pack is not None and pack.items:
            session.send(MsgId.PackNotice, pack, 0)

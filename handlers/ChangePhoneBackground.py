from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId

from proto.net_pb2 import (
    ChangePhoneBackgroundReq,
    ChangePhoneBackgroundRsp,
    StatusCode,
    EBagItemTag,
)

import utils.db as db
from utils import item_mgr
from utils.res_loader import res


def _wallpaper_ids():
    """Mobile wallpapers are Item rows with WallPaper tag (not Phone.phone cases)."""
    tag = int(EBagItemTag.EBagItemTag_WallPaper)
    return {
        e["i_d"]
        for e in res.get("Item", {}).get("item", {}).get("datas") or ()
        if isinstance(e, dict)
        and e.get("i_d")
        and e.get("new_bag_item_tag") == tag
    }


@packet_handler(MsgId.ChangePhoneBackgroundReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = ChangePhoneBackgroundReq()
        req.ParseFromString(data)

        rsp = ChangePhoneBackgroundRsp()

        wallpapers = _wallpaper_ids()
        if wallpapers and req.phone_background not in wallpapers:
            rsp.status = StatusCode.StatusCode_CFG_NOT_FOUND
            session.send(MsgId.ChangePhoneBackgroundRsp, rsp, packet_id)
            return
        # Must own the wallpaper item (starter 8000 is granted on create).
        if item_mgr.get_num(session.player_id, req.phone_background) < 1:
            rsp.status = StatusCode.StatusCode_ITEM_NOT_ENOUGH
            session.send(MsgId.ChangePhoneBackgroundRsp, rsp, packet_id)
            return

        rsp.status = StatusCode.StatusCode_OK
        rsp.phone_background = req.phone_background
        db.set_players_info(session.player_id, "phone_background", req.phone_background)

        session.send(
            MsgId.ChangePhoneBackgroundRsp, rsp, packet_id
        )  # 更换手机背景 1517 1518

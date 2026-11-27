from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId

import pickle
from utils import safe_pickle

from proto.net_pb2 import GachaListReq, GachaListRsp, StatusCode
from utils import gacha_pool
import utils.db as db


@packet_handler(MsgId.GachaListReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        rsp = GachaListRsp()
        rsp.status = StatusCode.StatusCode_OK
        for gacha_id in gacha_pool.list_visible_gacha_ids():
            data_row = gacha_pool.resolve_info(gacha_id)
            tmp = rsp.gachas.add()
            tmp.gacha_id = gacha_id
            tmp.gacha_times = db.get_total_gacha_num(session.player_id, gacha_id)
            if data_row.get("big_guarantee_pool_i_d") or gacha_pool.is_special_banner(
                gacha_id
            ):
                cap = int(data_row.get("max_times") or 90)
                tmp.guarantee = max(
                    0, cap - db.get_gacha_guarantee(session.player_id, gacha_id)
                )
            # Optional UP item (OptionalUpPoolItem persistence)
            raw = db.get_kv(session.player_id, "gacha_optional_up", str(gacha_id))
            if raw:
                up = safe_pickle.loads(raw)
                tmp.optional_up_item = up.get("item_id", 0)
                tmp.choose_pool_id = up.get("pool_id", 0)
        session.send(MsgId.GachaListRsp, rsp, packet_id)

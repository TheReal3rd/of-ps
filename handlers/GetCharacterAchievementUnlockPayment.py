from config import Config
from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId

from proto.net_pb2 import (
    GetCharacterAchievementUnlockPaymentReq,
    GetCharacterAchievementUnlockPaymentRsp,
    StatusCode,
    Character,
    PackNotice,
)

import utils.db as db
from utils import item_mgr
from utils import shop_state

"""
# 付费解锁角色成就(Salvager Master track) 1483 1484
客户端以 Shop(shop_id=1_000_000+character_id, 500 菱石)扣费,
并/或走本协议置 Character.is_unlock_payment。
Rsp.update_item 为 repeated ItemDetail — 必须 .add()。
"""


@packet_handler(MsgId.GetCharacterAchievementUnlockPaymentReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = GetCharacterAchievementUnlockPaymentReq()
        req.ParseFromString(data)

        # Serialize with ShopBuy so concurrent Master unlocks cannot double-charge.
        with shop_state.purchase_lock(session.player_id):
            self._unlock(session, req, packet_id)

    def _unlock(self, session, req, packet_id: int):
        rsp = GetCharacterAchievementUnlockPaymentRsp()
        rsp.character_id = req.character_id

        characters = db.get_characters(session.player_id, req.character_id)
        if not characters:
            rsp.status = StatusCode.StatusCode_BAD_REQ
            session.send(
                MsgId.GetCharacterAchievementUnlockPaymentRsp, rsp, packet_id
            )
            return

        chr = Character()
        chr.ParseFromString(characters[0])
        shop_id = shop_state.character_payment_shop_id(req.character_id)

        if not chr.is_unlock_payment:
            # Already paid via ShopBuy (or stuck after a failed grant): just flag.
            healed = shop_state.heal_character_payment_from_shop(
                session.player_id, shop_id
            )
            if healed is not None and healed.is_unlock_payment:
                chr = healed
            else:
                # Re-read under lock in case another path unlocked mid-flight.
                characters = db.get_characters(session.player_id, req.character_id)
                if characters:
                    chr.ParseFromString(characters[0])
                if chr.is_unlock_payment:
                    shop_state.mark_payment_shop_bought(session.player_id, shop_id)
                else:
                    cost_id = int(
                        getattr(Config, "CHARACTER_ACHIEVE_PAYMENT_ITEM_ID", 108)
                        or 108
                    )
                    cost_n = int(
                        getattr(Config, "CHARACTER_ACHIEVE_PAYMENT_COST", 500) or 500
                    )
                    pack = PackNotice()
                    pack.status = StatusCode.StatusCode_OK
                    if cost_n > 0 and not item_mgr.consume_items(
                        session.player_id,
                        [(cost_id, cost_n)],
                        pack_notice=pack,
                        session=session,
                    ):
                        rsp.status = StatusCode.StatusCode_ITEM_NOT_ENOUGH
                        session.send(
                            MsgId.GetCharacterAchievementUnlockPaymentRsp,
                            rsp,
                            packet_id,
                        )
                        return
                    for it in pack.items:
                        rsp.update_item.add().CopyFrom(it)
                    changed, chr = shop_state.ensure_character_payment_unlocked(
                        session.player_id, req.character_id
                    )
                    if chr is None:
                        # Refund currency if character blob vanished mid-buy.
                        if cost_n > 0:
                            item_mgr.grant_items(
                                session.player_id,
                                [(cost_id, cost_n)],
                                session=session,
                            )
                        rsp.status = StatusCode.StatusCode_FAIL
                        session.send(
                            MsgId.GetCharacterAchievementUnlockPaymentRsp,
                            rsp,
                            packet_id,
                        )
                        return
                    shop_state.mark_payment_shop_bought(session.player_id, shop_id)
                    if pack.items:
                        session.send(MsgId.PackNotice, pack, 0)
                    _ = changed
        else:
            # Keep shop buy_times mirrored for ShopInfo / heal paths.
            shop_state.mark_payment_shop_bought(session.player_id, shop_id)

        detail = shop_state.character_payment_item_detail(req.character_id, chr)
        rsp.update_item.add().CopyFrom(detail)
        rsp.status = StatusCode.StatusCode_OK
        rsp.is_unlock = True
        session.send(MsgId.GetCharacterAchievementUnlockPaymentRsp, rsp, packet_id)

        notice = PackNotice()
        notice.status = StatusCode.StatusCode_OK
        notice.items.add().CopyFrom(detail)
        session.send(MsgId.PackNotice, notice, 0)

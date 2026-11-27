from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId


from proto.net_pb2 import (
    MultipleActionAcceptReq,
    MultipleActionAcceptRsp,
    SendMultipleActionCompleteNotice,
    StatusCode,
)
import utils.db as db
from utils.res_loader import res
from server.scene_data import get_session


def _mp_row_for_action(action_id: int):
    """Resolve multiplayer_expression for a wait / starter / acceptor action id.

    Client Accept carries the wait action (e.g. hug 10000), while the sheet
    stores starter/requester play ids (10001/10002). Expression.expression
    links wait action_i_d → multiplayer_i_d.
    """
    datas = res.get("Expression", {}).get("expression", {}).get("datas", [])
    mp_datas = (
        res.get("Expression", {}).get("multiplayer_expression", {}).get("datas", [])
    )
    for expr in datas:
        if not isinstance(expr, dict):
            continue
        for g in expr.get("expression_group_info") or []:
            if not isinstance(g, dict):
                continue
            if g.get("action_i_d") != action_id:
                continue
            mid = g.get("multiplayer_i_d")
            if not mid:
                continue
            for e in mp_datas:
                if isinstance(e, dict) and e.get("i_d") == mid:
                    return e

    for e in mp_datas:
        if not isinstance(e, dict):
            continue
        starter = e.get("starter_play_action_i_d")
        requester = e.get("requester_play_action_i_d")
        if action_id in (starter, requester):
            return e
        # Wait anim is typically starter - 1 when starter/acceptor differ.
        if (
            starter
            and requester
            and starter != requester
            and action_id == int(starter) - 1
        ):
            return e
    return None


def _broadcast_complete(session, action_id: int, from_player_id: int, status: int):
    notice = SendMultipleActionCompleteNotice()
    notice.status = status
    notice.action_id = action_id
    notice.from_player_id = from_player_id
    notice.action_player_ids.append(from_player_id)
    notice.action_player_ids.append(session.player_id)
    for s in get_session():
        if s.scene_id == session.scene_id and s.channel_id == session.channel_id:
            s.send(MsgId.SendMultipleActionCompleteNotice, notice, 0)  # 1980


@packet_handler(MsgId.MultipleActionAcceptReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = MultipleActionAcceptReq()
        req.ParseFromString(data)

        rsp = MultipleActionAcceptRsp()

        # Live client sends status=NONE (0) on accept; FAIL (2) on reject.
        accepted = req.status in (StatusCode.StatusCode_NONE, StatusCode.StatusCode_OK)

        if not accepted:
            rsp.status = StatusCode.StatusCode_OK
            session.send(MsgId.MultipleActionAcceptRsp, rsp, packet_id)
            # Tell the requester the invite was declined.
            _broadcast_complete(
                session,
                req.action_id,
                req.from_player_id,
                StatusCode.StatusCode_FAIL,
            )
            return

        # Intimacy gate from Expression.multiplayer_expression (-1 = unlimited).
        row = _mp_row_for_action(req.action_id)
        limit = int(row.get("intimacy_limit", -1)) if row else -1
        if limit >= 0:
            _friend = db.get_friend_info(
                session.player_id, req.from_player_id, "friend_intimacy"
            )
            intimacy = _friend[0] if _friend else 0
            if intimacy < limit:
                rsp.status = StatusCode.StatusCode_FRIEND_INTIMACY_NOT_ENOUGH
                session.send(MsgId.MultipleActionAcceptRsp, rsp, packet_id)
                return

        rsp.status = StatusCode.StatusCode_OK
        session.send(MsgId.MultipleActionAcceptRsp, rsp, packet_id)  # 1977,1978

        # Accept → broadcast complete so both clients play starter/acceptor anims.
        _broadcast_complete(
            session,
            req.action_id,
            req.from_player_id,
            StatusCode.StatusCode_OK,
        )

from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId
from proto.net_pb2 import (
    VerifyLoginTokenReq,
    VerifyLoginTokenRsp,
    StatusCode,
    PlayerOfflineRsp,
    PlayerOfflineReason,
)
import utils.db as db
from server.scene_data import _session_list as session_list, lock_session
from utils.login_gate import login_critical
import logging

logger = logging.getLogger(__name__)


@packet_handler(MsgId.VerifyLoginTokenReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        with login_critical():
            self._handle(session, data, packet_id)

    def _handle(self, session, data: bytes, packet_id: int):
        req = VerifyLoginTokenReq()
        req.ParseFromString(data)

        rsp = VerifyLoginTokenRsp()
        rsp.status = StatusCode.StatusCode_OK
        # A blank id used to become user 9000000. That is not a login.
        if not str(req.sdk_uid or "").strip():
            rsp.status = StatusCode.StatusCode_FAIL
            session.send(MsgId.VerifyLoginTokenRsp, rsp, packet_id)
            return
        _uid = db.get_user_id(req.sdk_uid)
        try:
            user_id = int(_uid)
        except (TypeError, ValueError):
            rsp.status = StatusCode.StatusCode_FAIL
            session.send(MsgId.VerifyLoginTokenRsp, rsp, packet_id)
            return

        from utils import login_security

        if login_security.verify_token_enabled() and not db.verify_sdk_user_info(
            user_id, req.login_token
        ):
            rsp.status = StatusCode.StatusCode_FAIL
            session.send(MsgId.VerifyLoginTokenRsp, rsp, packet_id)
            return

        try:
            player_id = int(db.get_player_id(user_id))
        except Exception:
            logger.exception("get_player_id failed for user_id=%s", user_id)
            rsp.status = StatusCode.StatusCode_SYS_ERR
            session.send(MsgId.VerifyLoginTokenRsp, rsp, packet_id)
            return

        if player_id <= 0:
            rsp.status = StatusCode.StatusCode_FAIL
            session.send(MsgId.VerifyLoginTokenRsp, rsp, packet_id)
            return

        # Reject banned accounts before attaching the session.
        # Fail closed: a ban-check error must not admit the account.
        try:
            from utils import moderation

            ban = moderation.get_ban(player_id)
            if ban is not None:
                rsp.status = StatusCode.StatusCode_ACCOUNT_BANNED
                session.send(MsgId.VerifyLoginTokenRsp, rsp, packet_id)
                return
        except Exception:
            logger.exception("ban check failed for player_id=%s", player_id)
            rsp.status = StatusCode.StatusCode_SYS_ERR
            session.send(MsgId.VerifyLoginTokenRsp, rsp, packet_id)
            return

        # Kick any other session claiming this account (including mid-login).
        # Never match player_id==0 (unverified peers).
        victims = []
        with lock_session:
            for other in list(session_list):
                if other is session:
                    continue
                try:
                    oid = int(getattr(other, "player_id", 0) or 0)
                except (TypeError, ValueError):
                    continue
                if oid != player_id:
                    continue
                victims.append(other)
                if other in session_list:
                    try:
                        session_list.remove(other)
                    except ValueError:
                        pass
                # NOTE: do NOT set other.running = False here. send() and the
                # old close() both short-circuit on `not running`, so clearing
                # it first dropped the PlayerOfflineRsp on the floor and (with
                # the old close guard) skipped the socket teardown too. Let the
                # send below queue the kick reason, then close() tears down.

        for other in victims:
            try:
                offline = PlayerOfflineRsp()
                offline.status = StatusCode.StatusCode_OK
                offline.reason = PlayerOfflineReason.PlayerOfflineReason_ANOTHER_LOGIN
                other.send(MsgId.PlayerOfflineRsp, offline, 0)
            except Exception:
                logger.debug(
                    "duplicate-login kick notify failed for %s",
                    getattr(other, "player_id", None),
                    exc_info=True,
                )
            try:
                other.close()
            except Exception:
                pass

        session.verified = True
        session.player_id = player_id
        rsp.user_id = user_id
        rsp.account_type = req.account_type
        rsp.sdk_uid = req.sdk_uid
        rsp.is_server_open = True
        rsp.time_left = 4294967295
        rsp.device_uuid = req.device_uuid

        session.send(MsgId.VerifyLoginTokenRsp, rsp, packet_id)  # 1001,1002

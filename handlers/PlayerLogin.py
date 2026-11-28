import time

from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId
from config import Config

from proto.net_pb2 import PlayerLoginReq, PlayerLoginRsp, StatusCode
import utils.db as db
import server.scene_data as scene_data
from utils import achieve_track
from utils.login_gate import login_critical
import logging

logger = logging.getLogger(__name__)


@packet_handler(MsgId.PlayerLoginReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        with login_critical():
            self._handle(session, data, packet_id)

    def _handle(self, session, data: bytes, packet_id: int):
        req = PlayerLoginReq()
        req.ParseFromString(data)

        rsp = PlayerLoginRsp()

        player_id = int(getattr(session, "player_id", 0) or 0)
        if not getattr(session, "verified", False) or player_id <= 0:
            rsp.status = StatusCode.StatusCode_ACCOUNT_UNAUTH
            session.send(MsgId.PlayerLoginRsp, rsp, packet_id)
            return
        # is_reconnect is a new socket, not a continuation of the old one.
        # Stamping PlayerLoginRsp with the previous session's last seq (the
        # capture showed 71, then 69) makes the client drop it and report
        # "Server reconnection failed" before it ever sends PlayerMainData.
        # Leave the per-connection counter at 1 so this reply stays seq 0,
        # same as the login that actually entered scene 100.

        infos = db.get_players_info(
            player_id,
            "region_name,register_time,server_time_zone,player_name,client_log_server_token,level",
        )
        if not infos:
            # Row missing (cache race / partial create) — ensure then retry once.
            try:
                db.get_player_id(player_id)
            except Exception:
                logger.exception("ensure player row failed for %s", player_id)
            infos = db.get_players_info(
                player_id,
                "region_name,register_time,server_time_zone,player_name,client_log_server_token,level",
            )
        if not infos:
            rsp.status = StatusCode.StatusCode_PLAYER_NOT_FOUND
            session.send(MsgId.PlayerLoginRsp, rsp, packet_id)
            return

        rsp.status = StatusCode.StatusCode_OK
        rsp.server_time_ms = int(time.time() * 1000)
        # 成就: 每日登录82(每自然日一次) + 队长等级36族同步
        # , 合并为一个动作帧
        with achieve_track.batch(session, notify=False):
            achieve_track.daily_login(session)
            achieve_track.captain_level(session, int(infos[5] or 1))
        (
            rsp.region_name,
            rsp.register_time,
            rsp.server_time_zone,
            rsp.player_name,
            rsp.client_log_server_token,
            _,
        ) = infos
        rsp.analysis_account_id = db.get_analysis_account_id(player_id)
        # rsp.server_time_zone # int(datetime.now(timezone.utc).astimezone().utcoffset().total_seconds())。。
        if not Config.SKIP_QUESTS and (
            not rsp.player_name
            or db.get_kv(player_id, "profile", "tutorial_pending", 0)
        ):
            session.scene_id = Config.TUTORIAL_SCENE_ID  # 新玩家
            session.channel_id = 1
        else:
            # Always land in Plaza (9999). Open-world Garden Day (1) must not
            # stick across logins — only restore the last plaza channel.
            plaza = int(getattr(Config, "DEFAULT_LOGIN_SCENE_ID", 9999) or 9999)
            default_ch = int(getattr(Config, "DEFAULT_LOGIN_CHANNEL_ID", 1) or 1)
            last_scene = int(db.get_kv(player_id, "profile", "last_scene_id", 0) or 0)
            last_channel = int(
                db.get_kv(player_id, "profile", "last_channel_id", 0) or 0
            )
            session.scene_id = plaza
            if last_scene == plaza and last_channel > 0:
                session.channel_id = last_channel
            else:
                live = scene_data.get_channel_id(player_id)
                session.channel_id = (
                    int(live) if live and last_scene == plaza else default_ch
                )
        rsp.scene_id = session.scene_id
        rsp.channel_id = session.channel_id
        session.send(MsgId.PlayerLoginRsp, rsp, packet_id)  # 1003,1004

        # Re-apply active mute notice after login so the client UI stays gated.
        try:
            from utils import moderation

            mute = moderation.get_mute(player_id)
            if mute is not None:
                moderation.notify_mute(session, mute)
        except Exception:
            pass

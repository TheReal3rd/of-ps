from utils import achieve_track as _at

from handlers.GardenPlaceCharacter import replay_placements

from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId
from config import Config

from proto.net_pb2 import (
    ChangeSceneChannelReq,
    ChangeSceneChannelRsp,
    SceneDataNotice,
    ServerSceneSyncDataNotice,
    StatusCode,
    SceneActionType,
    ChatMsgRecordInitNotice,
)

import server.scene_data as scene_data
import utils.db as db
from utils.res_loader import res
from utils import mail_rewards
from utils.pb_create import make_SceneDataNotice
from utils import achieve_track

_SCENE_IDS = None


def _scene_ids():
    global _SCENE_IDS
    if _SCENE_IDS is None:
        _SCENE_IDS = {
            sc["i_d"]
            for sc in res.get("Scene", {}).get("scene", {}).get("datas", [])
            if isinstance(sc, dict) and "i_d" in sc
        }
    return _SCENE_IDS


def _snap_to_target(session, target) -> None:
    """Spawn next to the target player (their live char1 pos/rot)."""
    try:
        tpos = target.scene_player.team.char1.pos
        trot = target.scene_player.team.char1.rot
    except Exception:
        return
    session.scene_player.team.char1.pos.CopyFrom(tpos)
    session.scene_player.team.char1.rot.CopyFrom(trot)
    session.pos[target.scene_id] = session.scene_player.team.char1.pos


@packet_handler(MsgId.ChangeSceneChannelReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = ChangeSceneChannelReq()
        req.ParseFromString(data)

        # Resolve teleport-to-player first. Client often sends only
        # target_player_label (scene_id=0) when joining another plaza.
        target_sid = None
        if req.target_player_label:
            for other in scene_data.get_session():
                if other.player_id == req.target_player_label:
                    target_sid = other
                    break
            if target_sid is None:
                rsp = ChangeSceneChannelRsp()
                rsp.status = StatusCode.StatusCode_PLAYER_NOT_FOUND
                rsp.scene_id = req.scene_id or session.scene_id
                rsp.channel_id = req.channel_label or session.channel_id
                rsp.channel_label = req.channel_label
                rsp.target_player_id = req.target_player_label
                session.send(MsgId.ChangeSceneChannelRsp, rsp, packet_id)
                return

        dest_scene = req.scene_id
        if target_sid is not None and not dest_scene:
            dest_scene = target_sid.scene_id
        if not dest_scene:
            dest_scene = session.scene_id

        # 场景须在 Scene.scene 配置内(含花园 9999)。
        # Join-player (target_player_label) trusts the live target scene —
        # client often omits scene_id (0), which must not yield CFG_NOT_FOUND.
        _scenes = _scene_ids()
        if (
            target_sid is None
            and _scenes
            and dest_scene not in _scenes
        ):
            rsp = ChangeSceneChannelRsp()
            rsp.status = StatusCode.StatusCode_CFG_NOT_FOUND
            rsp.scene_id = dest_scene
            rsp.channel_id = req.channel_label or session.channel_id
            session.send(MsgId.ChangeSceneChannelRsp, rsp, packet_id)
            return

        # 向其他玩家广播离开事件
        notice = ServerSceneSyncDataNotice()
        notice.status = StatusCode.StatusCode_OK
        d = notice.data.add()
        d.player_id = session.player_id
        sd = d.server_data.add()
        sd.action_type = SceneActionType.SceneActionType_LEAVE
        scene_data.up_scene_action(session.scene_id, session.channel_id, notice)

        if dest_scene == 9999:
            mail_rewards.settle_temp_pack(session)
        if dest_scene != session.scene_id:
            mail_rewards.recover_drops(session)
        if (
            session.scene_id == Config.TUTORIAL_SCENE_ID
            and dest_scene != session.scene_id
        ):
            db.del_kv(session.player_id, "profile", "tutorial_pending")

        session.scene_id = dest_scene
        if target_sid is not None:
            session.channel_id = target_sid.channel_id
            _snap_to_target(session, target_sid)
        else:
            # Garden (9999) uses a private channel (== player_id). Open-world
            # scenes must stay on channel 1 — falling back to player_id there
            # orphans the player from the shared world.
            if req.channel_label:
                session.channel_id = req.channel_label
            elif dest_scene == 9999:
                session.channel_id = session.player_id
            else:
                session.channel_id = 1
            # Client-supplied spawn when switching channels without a target.
            if req.pos.x or req.pos.y or req.pos.z:
                try:
                    session.scene_player.team.char1.pos.CopyFrom(req.pos)
                    if req.rot.x or req.rot.y or req.rot.z:
                        session.scene_player.team.char1.rot.CopyFrom(req.rot)
                    session.pos[dest_scene] = session.scene_player.team.char1.pos
                except Exception:
                    pass

        # Remember last scene for login (skip tutorial 100 once cleared).
        if dest_scene and dest_scene != Config.TUTORIAL_SCENE_ID:
            db.set_kv(session.player_id, "profile", "last_scene_id", int(dest_scene))
            db.set_kv(
                session.player_id, "profile", "last_channel_id", int(session.channel_id)
            )

        # 主线任务条件: 进入指定空间
        _at.report(session, "scene_enter", match=dest_scene)

        rsp = ChangeSceneChannelRsp()
        rsp.status = StatusCode.StatusCode_OK
        rsp.scene_id = dest_scene
        rsp.channel_id = session.channel_id
        rsp.channel_label = session.channel_id
        if target_sid is not None:
            rsp.target_player_id = target_sid.player_id

        # 成就: 切换频道
        achieve_track.report(session, "channel_switch")
        session.send(MsgId.ChangeSceneChannelRsp, rsp, packet_id)

        # 更新场景
        notice_scene = SceneDataNotice()
        notice_scene.CopyFrom(make_SceneDataNotice(session))
        session.send(MsgId.SceneDataNotice, notice_scene, 0)

        try:
            for i in db.get_chat_history(session.player_id):
                if not i.get("msg"):
                    continue
                rsp2 = ChatMsgRecordInitNotice()
                rsp2.status = StatusCode.StatusCode_OK
                rsp2.type = i["type"]
                for m in i["msg"]:
                    if not isinstance(m, dict):
                        continue
                    t1 = rsp2.msg.add()
                    for k, v in m.items():
                        if hasattr(t1, k):
                            try:
                                setattr(t1, k, v)
                            except Exception:
                                pass
                session.send(MsgId.ChatMsgRecordInitNotice, rsp2, packet_id)
        except Exception:
            pass

        # 回花园时将临时背包物品更新到仓库
        if dest_scene == 9999:
            # 重放花园已放置角色(客户端恢复椅子角色显示)
            replay_placements(session)

        # 广播加入消息
        notice = ServerSceneSyncDataNotice()
        notice.status = StatusCode.StatusCode_OK
        d = notice.data.add()
        d.player_id = session.player_id
        sd = d.server_data.add()
        sd.action_type = SceneActionType.SceneActionType_ENTER
        sd.player.CopyFrom(session.scene_player)
        scene_data.up_scene_action(session.scene_id, session.channel_id, notice)

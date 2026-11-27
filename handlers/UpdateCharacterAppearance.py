from config import Config
from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId

import logging

from proto.net_pb2 import (
    Character,
    CharacterAppearance,
    CharacterAppearanceUpdateNotice,
    UpdateCharacterAppearanceReq,
    UpdateCharacterAppearanceRsp,
    StatusCode,
    ServerSceneSyncDataNotice,
    SceneActionType,
    ItemDetail,
)
import utils.db as db
from utils import achieve_track
from utils.res_loader import res
from server.scene_data import get_session, up_scene_action

logger = logging.getLogger(__name__)


def _resolve_item_id(player_id, instance_or_item_id: int) -> int:
    """Appearance fields may carry items_s instance id or bare item id."""
    if not instance_or_item_id:
        return 0
    blob = db.get_item_detail(player_id, None, instance_or_item_id)
    if blob:
        detail = ItemDetail()
        detail.ParseFromString(blob)
        return int(detail.main_item.item_id or 0)
    return int(instance_or_item_id)


def _sync_scene_appearance(session, char_id: int, character: Character):
    """Push appearance (+ vehicle) onto the matching scene team slot."""
    for slot in (
        session.scene_player.team.char1,
        session.scene_player.team.char2,
        session.scene_player.team.char3,
    ):
        if slot.char_id != char_id:
            continue
        slot.character_appearance.CopyFrom(character.character_appearance)
        break

    # ScenePlayer.vehicle_item_id drives client vehicle detection / ride UI.
    vid = 0
    for slot in (
        session.scene_player.team.char1,
        session.scene_player.team.char2,
        session.scene_player.team.char3,
    ):
        if slot.character_appearance.vehicle_instance_id:
            vid = slot.character_appearance.vehicle_instance_id
            break
    if not vid:
        vid = character.character_appearance.vehicle_instance_id
    session.scene_player.vehicle_item_id = _resolve_item_id(session.player_id, vid)

    notice = ServerSceneSyncDataNotice()
    notice.status = StatusCode.StatusCode_OK
    entry = notice.data.add()
    entry.player_id = session.player_id
    sd = entry.server_data.add()
    sd.action_type = SceneActionType.SceneActionType_UPDATE_APPEARANCE
    sd.player.CopyFrom(session.scene_player)
    up_scene_action(session.scene_id, session.channel_id, notice)


@packet_handler(MsgId.UpdateCharacterAppearanceReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = UpdateCharacterAppearanceReq()
        req.ParseFromString(data)

        rsp = UpdateCharacterAppearanceRsp()
        rsp.status = StatusCode.StatusCode_OK
        rsp.char_id = req.char_id

        char_id = req.char_id
        chars = db.get_characters(session.player_id, char_id)

        _umbrellas = {
            u.get("item_i_d")
            for u in res.get("Umbrella", {}).get("umbrella", {}).get("datas", [])
            if isinstance(u, dict)
        }
        if (
            req.HasField("appearance")
            and req.appearance.umbrella_id
            and _umbrellas
            and req.appearance.umbrella_id not in _umbrellas
        ):
            rsp.status = StatusCode.StatusCode_CFG_NOT_FOUND
            session.send(MsgId.UpdateCharacterAppearanceRsp, rsp, packet_id)
            return

        if not chars:
            rsp.status = StatusCode.StatusCode_CharNotExist
            session.send(MsgId.UpdateCharacterAppearanceRsp, rsp, packet_id)
            return

        character = Character()
        character.ParseFromString(chars[0])

        if req.HasField("appearance"):
            appearance = req.appearance
            # Client sends partial updates (one non-default field). Proto3
            # scalars have no presence, so only apply non-default values.
            default_appearance = CharacterAppearance()
            for field_name in Config.UPDATE_CHARACTER_APPEARANCE_FIELDS:
                new_val = getattr(appearance, field_name)
                if new_val != getattr(default_appearance, field_name):
                    setattr(character.character_appearance, field_name, new_val)

        db.set_character(session.player_id, char_id, character.SerializeToString())

        if req.HasField("appearance") and req.appearance.umbrella_id:
            achieve_track.report(session, "change_umbrella", match=2)
        if achieve_track.captain_id(session.player_id) == char_id:
            achieve_track.report(session, "appearance_change")

        if req.HasField("appearance") and req.appearance.badge:
            _team = db.get_players_info(session.player_id, "team") or []
            if _team:
                team_raw = _team[0]
                if isinstance(team_raw, (list, tuple)):
                    team_ids = {int(x) for x in team_raw if x}
                else:
                    team_ids = {
                        int(x)
                        for x in str(team_raw).replace(" ", "").split(",")
                        if x.strip().isdigit()
                    }
                if char_id in team_ids:
                    db.set_players_info(
                        session.player_id,
                        "team_leader_badge",
                        req.appearance.badge,
                    )

        rsp.appearance.CopyFrom(character.character_appearance)
        session.send(MsgId.UpdateCharacterAppearanceRsp, rsp, packet_id)

        try:
            _sync_scene_appearance(session, char_id, character)
        except Exception:
            logger.exception("appearance scene sync failed")

        notice = CharacterAppearanceUpdateNotice()
        notice.status = StatusCode.StatusCode_OK
        notice.appearance.CopyFrom(character.character_appearance)
        for s in get_session():
            if s.scene_id == session.scene_id and s.channel_id == session.channel_id:
                s.send(MsgId.CharacterAppearanceUpdateNotice, notice, 0)

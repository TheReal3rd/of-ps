from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId

from proto.net_pb2 import (
    CharacterGatherWeaponUpdateReq,
    CharacterGatherWeaponUpdateRsp,
    StatusCode,
    Character,
    ServerSceneSyncDataNotice,
    SceneActionType,
)

import utils.db as db
from server.scene_data import up_scene_action


def _team_ids(player_id):
    row = db.get_players_info(player_id, "team")
    if not row or row[0] is None:
        return ()
    team = row[0]
    if isinstance(team, (list, tuple)):
        return tuple(int(x) for x in team if x)
    if isinstance(team, str):
        return tuple(
            int(x) for x in team.replace(" ", "").split(",") if x.strip().isdigit()
        )
    return ()


@packet_handler(MsgId.CharacterGatherWeaponUpdateReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = CharacterGatherWeaponUpdateReq()
        req.ParseFromString(data)

        character_id = req.character_id
        weapon_id = req.weapon_id

        character_data = db.get_characters(session.player_id, character_id)
        if not character_data:
            rsp = CharacterGatherWeaponUpdateRsp()
            rsp.status = StatusCode.StatusCode_FAIL
            session.send(MsgId.CharacterGatherWeaponUpdateRsp, rsp, packet_id)
            return

        character = Character()
        character.ParseFromString(character_data[0])
        character.gather_weapon = weapon_id

        db.set_character(session.player_id, character_id, character.SerializeToString())

        # Sync the matching team slot (not always char1).
        if character_id in _team_ids(session.player_id):
            for slot in (
                session.scene_player.team.char1,
                session.scene_player.team.char2,
                session.scene_player.team.char3,
            ):
                if slot.char_id != character_id:
                    continue
                slot.gather_weapon = weapon_id
                break

            sy = ServerSceneSyncDataNotice()
            sy.status = StatusCode.StatusCode_OK
            data_entry = sy.data.add()
            data_entry.player_id = session.player_id
            tmp = data_entry.server_data.add()
            tmp.action_type = SceneActionType.SceneActionType_UPDATE_EQUIP
            tmp.player.CopyFrom(session.scene_player)
            up_scene_action(session.scene_id, session.channel_id, sy)

        rsp = CharacterGatherWeaponUpdateRsp()
        rsp.status = StatusCode.StatusCode_OK
        session.send(MsgId.CharacterGatherWeaponUpdateRsp, rsp, packet_id)

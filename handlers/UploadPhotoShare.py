from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId
import logging
import time

from proto.net_pb2 import (
    UploadPhotoShareReq,
    UploadPhotoShareRsp,
    StatusCode,
    Character,
    ItemDetail,
    PhotoShareOutfit,
)

import utils.db as db
import server.photo_share as ps
from utils import achieve_track
from utils.pb_create import _effective_outfit_preset

logger = logging.getLogger(__name__)


def _snapshot_outfits(player_id, character_id):
    """Serialize current outfit + dye for PhotoDetailInfo.outfits."""
    out = []
    if not character_id:
        return out
    chars = db.get_characters(player_id, character_id)
    if not chars:
        return out
    chr = Character()
    chr.ParseFromString(chars[0])
    preset = _effective_outfit_preset(chr)
    if preset is None:
        return out

    slots = (
        ("hat", "hat_dye_scheme_index"),
        ("hair", "hair_dye_scheme_index"),
        ("clothes", "clothes_dye_scheme_index"),
        ("ornament", "ornament_dye_scheme_index"),
    )
    for field, dye_field in slots:
        outfit_id = getattr(preset, field, 0) or 0
        if not outfit_id:
            continue
        entry = PhotoShareOutfit()
        entry.outfit_id = outfit_id
        dye_idx = getattr(preset, dye_field, 0) or 0
        blob = db.get_item_detail(player_id, outfit_id)
        if blob:
            item = ItemDetail()
            item.ParseFromString(blob)
            schemes = item.main_item.outfit.dye_schemes
            if 0 <= dye_idx < len(schemes):
                entry.dye_schemes.CopyFrom(schemes[dye_idx])
            elif schemes:
                entry.dye_schemes.CopyFrom(schemes[0])
        out.append(entry.SerializeToString())
    return out


def _snapshot_weapon(player_id, character_id):
    if not character_id:
        return 0
    chars = db.get_characters(player_id, character_id)
    if not chars:
        return 0
    chr = Character()
    chr.ParseFromString(chars[0])
    if not chr.equipment_presets:
        return 0
    current = next(
        (
            p
            for p in chr.equipment_presets
            if p.preset_index == chr.in_use_equipment_preset_index
        ),
        None,
    )
    if not current or not current.weapon:
        return 0
    blob = db.get_item_detail(player_id, None, current.weapon)
    if not blob:
        return 0
    item = ItemDetail()
    item.ParseFromString(blob)
    return int(item.main_item.weapon.weapon_id or item.main_item.item_id or 0)


@packet_handler(MsgId.UploadPhotoShareReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = UploadPhotoShareReq()
        req.ParseFromString(data)

        rsp = UploadPhotoShareRsp()

        if not req.file:
            rsp.status = StatusCode.StatusCode_BAD_REQ
            session.send(MsgId.UploadPhotoShareRsp, rsp, packet_id)
            return

        head, character_id, badge = 0, 0, 0
        try:
            row = db.get_players_info(
                session.player_id, "head,character_id,team_leader_badge"
            )
            if row:
                head = row[0] or 0
                character_id = row[1] or 0
                badge = row[2] or 0
        except Exception:
            logger.exception("photo upload player info")

        # Prefer captain / active team character for fashion snapshot.
        if not character_id:
            character_id = achieve_track.captain_id(session.player_id) or 0

        record = {
            "code": ps.new_photo_code(),
            "player_id": session.player_id,
            "player_name": session.player_name,
            "head": head or 0,
            "upload_time": int(time.time()),
            "title": req.title or "",
            "tag1": req.tag1 or "",
            "tag2": req.tag2 or "",
            "tag3": req.tag3 or "",
            "camera_param": req.camera_param.SerializeToString(),
            "is_activity": bool(req.is_activity),
            "activity_id": 0,
            "likes": set(),
            "favorites": set(),
            "dye_download_total": 0,
            "character_id": character_id or 0,
            "weapon_id": _snapshot_weapon(session.player_id, character_id),
            "badge": badge or 0,
            "outfits": _snapshot_outfits(session.player_id, character_id),
            "outfit_ids": [],
        }
        outfit_ids = []
        for blob in record["outfits"]:
            tmp = PhotoShareOutfit()
            tmp.ParseFromString(blob)
            if tmp.outfit_id:
                outfit_ids.append(tmp.outfit_id)
        record["outfit_ids"] = outfit_ids


        try:
            from http_server.server import store_photo_bytes

            store_photo_bytes(record["code"], req.file)
        except Exception:
            logger.exception("photo file write failed")
            rsp.status = StatusCode.StatusCode_FAIL
            session.send(MsgId.UploadPhotoShareRsp, rsp, packet_id)
            return

        with ps.lock_photo:
            my_num = sum(
                1 for r in ps.photos.values() if r["player_id"] == session.player_id
            )
            limit = ps.UPLOAD_MAX_BASE + ps.extra_upload_grid.get(session.player_id, 0)
            if my_num >= limit:
                rsp.status = StatusCode.StatusCode_PS_UPLOAD_LIMIT
                session.send(MsgId.UploadPhotoShareRsp, rsp, packet_id)
                return
            ps.photos[record["code"]] = record

        try:
            ps.save()
        except Exception:
            logger.exception("photo persist failed")

        try:
            achieve_track.collection(session, "photo")
        except Exception:
            logger.exception("photo achieve track")

        rsp.status = StatusCode.StatusCode_OK
        ps.fill_detail(rsp.info, record, session.player_id)
        session.send(MsgId.UploadPhotoShareRsp, rsp, packet_id)  # 2551,2552

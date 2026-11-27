from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId

from proto.net_pb2 import SceneSitVehicleReq, SceneSitVehicleRsp, StatusCode

from server.scene_data import get_session, set_vehicle_seat


@packet_handler(MsgId.SceneSitVehicleReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = SceneSitVehicleReq()
        req.ParseFromString(data)

        # Track seat occupancy so SceneDataNotice can replay vehicle_info_list.
        set_vehicle_seat(
            session.scene_id,
            session.channel_id,
            req.chair_id,
            req.seat_id,
            session.player_id if req.is_sit else None,
        )

        rsp = SceneSitVehicleRsp()
        rsp.status = StatusCode.StatusCode_OK
        rsp.player_id = session.player_id
        rsp.chair_id = req.chair_id
        rsp.seat_id = req.seat_id
        rsp.is_sit = req.is_sit
        session.send(MsgId.SceneSitVehicleRsp, rsp, packet_id)

        # Broadcast to others in the same scene/channel (same pattern as chair).
        for other in get_session():
            if (
                other.player_id != session.player_id
                and other.scene_id == session.scene_id
                and other.channel_id == session.channel_id
            ):
                other.send(MsgId.SceneSitVehicleRsp, rsp, 0)

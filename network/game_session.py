import logging
import struct
import socket
from collections import deque
from threading import Lock, RLock, Event, Thread
from google.protobuf.message import Message
from network.msg_id import MsgId

from cramjam import snappy
from config import Config
from proto.net_pb2 import ScenePlayer, PosColor, PacketHead
from network.packet_factory import PacketFactory

logger = logging.getLogger(__name__)

# 预编译常量
_HEADER_STRUCT = struct.Struct(">H")
_UNAUTH_CMDS = frozenset((1001, 1007, 2201, 2203))
# Login handshake replies are unsequenced. Ping replies (1008) must keep a
# real seq: the client heartbeat ignores seq 0, waits about ten seconds, then
# drops the socket and reports "Server reconnection failed".
_NOSEQ_CMDS = frozenset((1002, 1004, 1006))
_COMPRESS_THRESHOLD = Config.COMPRESS_THRESHOLD

id_to_name = {
    v: k
    for k, v in vars(MsgId).items()
    if not k.startswith("__") and isinstance(v, int)
}


class SendTask:
    __slots__ = ("msg_id", "data", "packet_id", "is_bin")

    def __init__(self, msg_id, data, packet_id, is_bin):
        self.msg_id = msg_id
        self.data = data
        self.packet_id = packet_id
        self.is_bin = is_bin


class GameSession:

    __slots__ = (
        "socket",
        "address",
        "_recv_buf",
        "_recv_len",
        "_recv_mv",
        "_send_queue",
        "_send_lock",
        "_send_event",
        "_send_thread",
        "_seq_id",
        "_resume_seq",
        # 预分配的临时 buffer
        "_write_head_buf",
        # 玩家状态
        "player_id",
        "player_name",
        "scene_id",
        "channel_id",
        "chat_channel_id",
        "avatar_id",
        "badge_id",
        "scene_player",
        "temp_pack",
        "pos",
        "drop_items",
        "drop_lock",
        "color_data",
        "fishing",
        "fishing_cast_token",
        "dungeon",
        "quests",
        "running",
        "verified",
        "logged_in",
        "remote",
    )

    HEADER_LENGTH = 2
    # Photo uploads embed image bytes in UploadPhotoShareReq; 64KiB was too small
    # and caused the TCP reader to stall (recv into a full buffer → disconnect).
    _RECV_BUF_SIZE = 256 * 1024
    _RECV_BUF_MAX = 32 * 1024 * 1024
    _SEND_BATCH_LIMIT = 50  # 每次最多从队列取多少包

    def __init__(self, client_socket: socket.socket, address):
        self.socket = client_socket
        self.address = address

        # TCP优化
        client_socket.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        client_socket.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 524288)
        client_socket.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 262144)
        # Keepalive so a vanished peer (power loss / NAT drop with no FIN) is
        # detected instead of parking recv_into forever and leaking a session
        # slot plus a phantom "online" player.
        self._enable_keepalive(client_socket)

        self._recv_buf = bytearray(self._RECV_BUF_SIZE)
        self._recv_mv = memoryview(self._recv_buf)
        self._recv_len = 0

        self._send_queue: deque[SendTask] = deque()
        self._send_lock = Lock()
        self._send_event = Event()

        self._write_head_buf = bytearray(128)

        self._seq_id = 1
        self._resume_seq = False

        self.player_id = 0
        self.player_name = ""
        self.scene_id = 9999
        self.channel_id = 1
        self.chat_channel_id = 1
        self.avatar_id = 41101
        self.badge_id = 0
        self.scene_player = ScenePlayer()
        self.temp_pack = []
        self.pos = {}
        self.drop_items = {}
        self.drop_lock = RLock()
        self.color_data = [
            None,
            None,
            PosColor(),
        ]  # SwirlNoiseGenHelper,noise_texture_id,color
        self.fishing = False
        self.fishing_cast_token = 0
        self.dungeon = [
            0,
            0,
            0,
            -1,
        ]  # dungeon_id, start_time, use_time, double_team_iter
        self.quests = {}

        self.running = True
        self.verified = False
        self.logged_in = False
        self.remote = False

    @staticmethod
    def _enable_keepalive(sock: socket.socket) -> None:
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        except OSError:
            return
        # Idle 60s, probe every 15s, drop after 4 misses (~2 min to detect).
        for opt, value in (
            ("TCP_KEEPIDLE", 60),
            ("TCP_KEEPINTVL", 15),
            ("TCP_KEEPCNT", 4),
        ):
            code = getattr(socket, opt, None)
            if code is not None:
                try:
                    sock.setsockopt(socket.IPPROTO_TCP, code, value)
                except OSError:
                    pass

    def run(self):
        self._send_thread = Thread(
            target=self._send_loop, daemon=True, name=f"sender-{self.address}"
        )
        self._send_thread.start()

        sock = self.socket

        try:
            while self.running:
                self._grow_for_pending_packet()
                space = len(self._recv_buf) - self._recv_len
                if space <= 0:
                    if not self._grow_recv(len(self._recv_buf) + self._RECV_BUF_SIZE):
                        break
                    space = len(self._recv_buf) - self._recv_len
                n = sock.recv_into(
                    self._recv_mv[self._recv_len : self._recv_len + space]
                )
                if n == 0:
                    break
                self._recv_len += n
                self._process_buffer()
        except OSError:
            pass
        except Exception as e:
            logger.exception(f"Session error: {e}")
        finally:
            self.close()

    def _grow_recv(self, needed: int) -> bool:
        """Expand recv buffer up to _RECV_BUF_MAX. Returns False if over cap."""
        if needed <= len(self._recv_buf):
            return True
        if needed > self._RECV_BUF_MAX:
            logger.error(
                "recv packet needs %s bytes (> max %s); closing session",
                needed,
                self._RECV_BUF_MAX,
            )
            return False
        new_size = len(self._recv_buf)
        while new_size < needed:
            new_size = min(new_size * 2, self._RECV_BUF_MAX)
        nb = bytearray(new_size)
        nb[: self._recv_len] = self._recv_buf[: self._recv_len]
        self._recv_buf = nb
        self._recv_mv = memoryview(nb)
        return True

    def _grow_for_pending_packet(self):
        """If a partial PacketHead is buffered, grow to fit the full frame."""
        end = self._recv_len
        if end < 2:
            return
        hlen = _HEADER_STRUCT.unpack_from(self._recv_buf, 0)[0]
        hend = 2 + hlen
        if end < hend:
            return
        try:
            head = PacketHead()
            head.ParseFromString(bytes(self._recv_mv[2:hend]))
        except Exception:
            return
        needed = hend + int(head.body_len or 0)
        if needed > len(self._recv_buf):
            self._grow_recv(needed)

    def _process_buffer(self):
        buf = self._recv_buf
        pos = 0
        end = self._recv_len

        while pos + 2 <= end:
            hlen = _HEADER_STRUCT.unpack_from(buf, pos)[0]
            hend = pos + 2 + hlen
            if hend > end:
                break

            head = PacketHead()
            head.ParseFromString(bytes(self._recv_mv[pos + 2 : hend]))

            msg_id = head.msg_id
            if msg_id not in Config.DEBUG_PACKET_PASS:
                logger.debug(f"Received message: {id_to_name.get(msg_id)}")
            # 阻止未授权访问：授权校验已下沉到 PacketFactory 的 per-connection
            # lane 中按收包顺序执行。此前在收包线程里立即判断 self.verified 会
            # 与异步执行的 VerifyLoginToken(1001) handler 竞争——当 1001 与其后
            # 的报文被同一次 recv 读入（TLS relay 会把客户端的首批写入合并成一个
            # 记录）时，verified 尚未被置位，导致连接被错误关闭、客户端重连并反复
            # 重发整套登录同步包（“封包风暴”）。改在 lane 中判断即可保证 1001 先于
            # 后续报文完成授权。

            pend = hend + head.body_len
            if pend > len(self._recv_buf):
                # Move partial frame to front then grow for the next read.
                if pos > 0:
                    rem = end - pos
                    if rem > 0:
                        self._recv_buf[:rem] = self._recv_buf[pos:end]
                    self._recv_len = rem
                if not self._grow_recv(pend - pos if pos else pend):
                    self.close()
                return
            if pend > end:
                break

            body = bytes(self._recv_mv[hend:pend])
            if head.flag == 1:
                body = snappy.decompress_raw(body)

            PacketFactory.process_packet(msg_id, body, head.packet_id, self)
            pos = pend

        if pos > 0:
            rem = end - pos
            if rem > 0:
                self._recv_buf[:rem] = self._recv_buf[pos:end]
            self._recv_len = rem

    def send(self, msg_id: int, message: Message, packet_id: int, is_bin: bool = False):
        if msg_id not in Config.DEBUG_PACKET_PASS:
            logger.debug(f"Sending message: {id_to_name.get(msg_id)}")
        if not self.running:
            return

        # 防止message被修改导致并发问题
        data_bytes = message if is_bin else message.SerializeToString()
        try:
            import utils.packet_trace as packet_trace

            if not is_bin:
                packet_trace.trace("send", msg_id, self, packet_id, data_bytes)
            else:
                packet_trace.trace(
                    "send",
                    msg_id,
                    self,
                    packet_id,
                    data_bytes if isinstance(data_bytes, (bytes, bytearray)) else b"",
                    note="binary payload",
                )
        except Exception:
            pass

        # 构造任务对象
        task = SendTask(msg_id, data_bytes, packet_id, is_bin)

        # 入队
        with self._send_lock:
            self._send_queue.append(task)
            # 队列之前为空时才设置事件, 减少syscall
            if len(self._send_queue) == 1:
                self._send_event.set()

    def _send_loop(self):
        sock = self.socket
        queue = self._send_queue
        lock = self._send_lock
        event = self._send_event

        # 减少内存碎片
        out_buf = bytearray(65536)

        # 避免频繁创建销毁
        head_proto = PacketHead()

        while self.running:
            event.wait()
            tasks = []
            with lock:
                # 一次性取空,减少锁竞争
                while queue and len(tasks) < self._SEND_BATCH_LIMIT:
                    tasks.append(queue.popleft())

                if not queue:
                    event.clear()
                else:
                    pass

            if not tasks:
                continue

            current_offset = 0

            for task in tasks:
                body = task.data
                body_len = len(body)

                flag = 0
                if body_len > _COMPRESS_THRESHOLD:
                    flag = 1
                    body = snappy.compress_raw(body)
                    body_len = len(body)

                head_proto.Clear()
                head_proto.msg_id = task.msg_id
                if task.packet_id:
                    head_proto.packet_id = task.packet_id
                head_proto.flag = flag
                head_proto.body_len = body_len

                # A resumed login has to continue the seq the client already
                # accepted. A zero seq on that PlayerLoginRsp is rejected.
                resume = task.msg_id == MsgId.PlayerLoginRsp and getattr(
                    self, "_resume_seq", False
                )
                if task.msg_id in _NOSEQ_CMDS and not resume:
                    head_proto.seq_id = 0
                else:
                    head_proto.seq_id = self._seq_id
                    self._seq_id += 1

                h_data = head_proto.SerializeToString()
                h_len = len(h_data)

                total_pkt_len = 2 + h_len + body_len

                required_size = current_offset + total_pkt_len
                if required_size > len(out_buf):
                    new_size = max(len(out_buf) * 2, required_size + 8192)
                    new_buf = bytearray(new_size)
                    new_buf[:current_offset] = out_buf[:current_offset]
                    out_buf = new_buf

                _HEADER_STRUCT.pack_into(out_buf, current_offset, h_len)

                out_buf[current_offset + 2 : current_offset + 2 + h_len] = h_data

                body_start = current_offset + 2 + h_len
                out_buf[body_start : body_start + body_len] = body

                current_offset += total_pkt_len

            # 批量发送 IO
            if current_offset > 0:
                try:
                    # memoryview 避免切片复制
                    sock.sendall(memoryview(out_buf)[:current_offset])
                except OSError:
                    self.close()
                    break
                except Exception as e:
                    logger.error(f"Send loop error: {e}")
                    self.close()
                    break

    def close(self):
        # Idempotent teardown. Must NOT early-return on `not self.running`:
        # the duplicate-login kick in VerifyLoginToken flips `running` to False
        # before calling close(), and the old guard then skipped shutdown/close
        # entirely — leaving a half-open "ghost" socket the client only noticed
        # after a long TCP delay, so it kept reconnecting and replaying login.
        # shutdown()/close() are already guarded, so repeated calls are safe.
        self.running = False
        self._send_event.set()
        try:
            self.socket.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self.socket.close()
        except OSError:
            pass

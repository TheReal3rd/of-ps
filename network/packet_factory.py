import logging
import time
from typing import Dict
from concurrent.futures import ThreadPoolExecutor
import traceback

from network.packet_handler import PacketHandler
from utils import debug_log
from utils.scanner import scan_handlers
from network.msg_id import MsgId
from config import Config
from proto import net_pb2
import utils.packet_trace as packet_trace

logger = logging.getLogger(__name__)

id_to_name = {
    v: k
    for k, v in vars(MsgId).items()
    if not k.startswith("__") and isinstance(v, int)
}


class PacketFactory:
    _handlers: Dict[int, PacketHandler] = {}
    _executor: ThreadPoolExecutor = None

    # Ordered on the calling session thread (per-connection sequencing).
    # Other sessions keep running in parallel; heavy work must not hold lock_db long.
    _SYNC_CMDS = frozenset((1001, 1003, 1005))

    @classmethod
    def initialize_handlers(cls, package_name: str):
        """Scan and register all packet handlers"""
        try:
            # 初始化线程池
            cls._executor = ThreadPoolExecutor(
                max_workers=Config.PACKET_POOL_MAX_WORKERS, thread_name_prefix="packet"
            )

            handler_classes = scan_handlers(package_name)

            for handler_class in handler_classes:
                if hasattr(handler_class, "msg_id"):
                    instance = handler_class()
                    cls._handlers[handler_class.msg_id] = instance
                    # logger.debug(f"Registered handler for msg_id: {handler_class.msg_id}")

            logger.info(f"Registered {len(cls._handlers)} handlers in total")

        except Exception as e:
            exception_traceback = traceback.format_exc()
            logger.error(f"Failed to register handlers: {exception_traceback}")

    @classmethod
    def process_packet(cls, msg_id: int, data: bytes, packet_id: int, session):
        """Process incoming packet"""
        handler = cls._handlers.get(msg_id)
        packet_trace.trace("recv", msg_id, session, packet_id, data)

        if handler:
            if (
                msg_id in cls._SYNC_CMDS
                or msg_id in Config.DUNGEON_ORDERED_MESSAGE_IDS
                or (session.dungeon[0] and msg_id in Config.DUNGEON_POINT_MESSAGE_IDS)
            ):
                # 登录链路及副本状态按收包顺序执行，结算不能被退出/重进抢先。
                cls._handle_packet(handler, session, data, packet_id, msg_id)
            else:
                # 其余全部并发(钓鱼等延迟语义由 handler 自行用 Timer 实现)
                cls._executor.submit(
                    cls._handle_packet, handler, session, data, packet_id, msg_id
                )
        else:
            logger.warning(f"No handler found for msg_id: {msg_id}")
            debug_log.handler_action(
                msg_id=msg_id,
                msg=id_to_name.get(msg_id, ""),
                handler="",
                session=session,
                packet_id=packet_id,
                ok=False,
                ms=0,
                error="no handler",
            )
            packet_trace.trace_missing(msg_id, data, session, packet_id)
            cls._log_unknown_packet(msg_id, data)
            # StatusCode_FAIL = 2 → protobuf field 1 varint 2 = \x08\x02
            session.send(msg_id + 1, b"\x08\x02", packet_id, True)
            packet_trace.trace(
                "send",
                msg_id + 1,
                session,
                packet_id,
                b"\x08\x02",
                note="auto-FAIL for missing handler",
                extra={"status": 2, "status_name": "StatusCode_FAIL"},
            )
            try:
                from utils.system_chat import notify_system

                area = id_to_name.get(msg_id, f"msg_{msg_id}")
                notify_system(session, f"[Error] {area}: no handler registered")
            except Exception:
                logger.debug("system chat missing-handler notify failed", exc_info=True)

    @classmethod
    def _handle_packet(cls, handler, session, data: bytes, packet_id: int, msg_id: int):
        started = time.perf_counter()
        ok = True
        error = ""
        try:
            handler.handle(session, data, packet_id)
        except Exception as exc:
            ok = False
            error = f"{type(exc).__name__}: {exc}"
            exception_traceback = traceback.format_exc()
            logger.error(f"Error processing {msg_id} packet: \n{exception_traceback}")
            packet_trace.trace_error(
                msg_id, data, session, packet_id, exc=exception_traceback
            )
            cls._log_unknown_packet(msg_id, data)
            try:
                session.send(msg_id + 1, b"\x08\x02", packet_id, True)
            except Exception:
                logger.debug("failed to send auto-FAIL for msg_id %s", msg_id)
            packet_trace.trace(
                "send",
                msg_id + 1,
                session,
                packet_id,
                b"\x08\x02",
                note="auto-FAIL for handler exception",
                extra={"status": 2, "status_name": "StatusCode_FAIL"},
            )
            # Surface which area failed in the player's System chat channel.
            try:
                from utils.system_chat import notify_handler_error

                area = id_to_name.get(msg_id) or getattr(
                    handler.__class__, "__module__", ""
                ).rsplit(".", 1)[-1]
                if not area or area.startswith("__"):
                    area = f"msg_{msg_id}"
                notify_handler_error(session, area, exc)
            except Exception:
                logger.debug("system chat error notify failed", exc_info=True)
        finally:
            debug_log.handler_action(
                msg_id=msg_id,
                msg=id_to_name.get(msg_id, ""),
                handler=f"{handler.__class__.__module__}.{handler.__class__.__name__}",
                session=session,
                packet_id=packet_id,
                ok=ok,
                ms=(time.perf_counter() - started) * 1000,
                error=error,
            )

    @classmethod
    def _log_unknown_packet(cls, msg_id: int, data: bytes):
        name = id_to_name.get(msg_id)
        if name:
            msg_class = getattr(net_pb2, name, None)
            if msg_class:
                try:
                    msg = msg_class()
                    msg.ParseFromString(data)
                    print(msg)
                except Exception:
                    pass
